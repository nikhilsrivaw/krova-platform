"""
One live call, orchestrated.

Three concurrent things happen for the length of a call: caller audio flows
in from Plivo, transcripts flow out of Sarvam's STT, and replies flow out
through Sarvam's TTS back to Plivo. This module is the state machine that
keeps them coherent.

Barge-in is the part worth reading carefully. When a caller talks over the
agent, three things must happen together:

  1. tell Plivo to stop playing whatever is queued (clearAudio) - otherwise
     the agent keeps talking into a call the caller has already redirected
  2. cancel the in-flight Claude generation - tokens generated for a reply
     nobody will hear are pure cost
  3. record only the words the caller actually heard before interrupting, so
     Claude's own memory of what it said matches reality - otherwise the next
     turn reasons from a sentence that was never fully spoken

Every turn - caller and agent - is written through the same ingest() every
other channel uses, with channel=voice. That single line is what makes a
phone call join the same customer record as their WhatsApp messages, with no
special-casing anywhere else in the platform.
"""

import asyncio
import re
import time
import uuid
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from datetime import datetime, timezone
from typing import Awaitable, Callable
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from shared.ai import actions as ai_actions
from shared.ai import agent as agent_module
from shared.ai import voice_guard
from shared.ai import context as agent_context
from shared.auth.encryption import decrypt
from shared.billing import usage
from shared.channels import ingest
from shared.channels.voice import keypad_menu, line_profile, plivo_client
from shared.care import post_call_actions
from shared.identity import resolver
from shared.team import briefing, call_routing, conflict
from shared.team import requests as team_requests
from shared.channels.voice.tenant import VoiceRoute
from shared.config.settings import settings
from shared.db.models import (
    Business,
    Call,
    Channel,
    ChannelConnection,
    Customer,
    Direction,
    IdentityKind,
    IntakeChannel,
    UsageEventType,
)
from shared.scheduling import booking as scheduling_booking
from shared.scheduling import queue_booking
from shared.utils.logging import get_logger, said

logger = get_logger(__name__)

# How long to wait after the caller stops speaking before treating the
# utterance as something the agent should answer. Sarvam's own VAD produces
# transcript.final, so this is a light debounce on top rather than the
# primary signal.
FINAL_DEBOUNCE_S = 0.3

SendAudio = Callable[[bytes], Awaitable[None]]
SendClear = Callable[[], Awaitable[None]]


# How long the partials must stop growing before a reply is speculated
# on. Short enough to land well inside Sarvam's own 500ms silence window,
# long enough that a caller drawing breath mid-sentence rearms it rather
# than burning a generation per word.
_SPECULATION_PAUSE_SECONDS = 0.3
_SPECULATION_ENABLED = True

# How alike a final transcript and the partial speculated on have to be
# for the generated reply to still answer the right question. Measured
# against real calls: Sarvam rewrites its own text when finalising a turn
# - dropping fillers ("Uh, can you..." -> "Can you..."), correcting proper
# nouns ("what crow" -> "what CROA"), and appending the last word or two
# ("am I talking to" -> "am I talking to Krova?"). Every one of those is
# the same question and a reply written against either is right, but exact
# comparison threw all of them away. A genuine change of subject scores
# far below this, and is still discarded.
_SPECULATION_MATCH_RATIO = 0.82

_PUNCTUATION = str.maketrans("", "", ".,!?;:'\"-–—")
# Sounds a speaker makes while thinking, which an STT may or may not keep.
_FILLERS = {"uh", "um", "er", "ah", "hmm", "mm", "haan", "acha"}


def _normalise_for_match(text: str) -> str:
    """Compare transcripts the way a listener would - words, not punctuation or fillers."""
    words = text.lower().translate(_PUNCTUATION).split()
    kept = [w for w in words if w not in _FILLERS]
    return " ".join(kept or words)


def _same_utterance(speculated: str, final: str) -> bool:
    a, b = _normalise_for_match(speculated), _normalise_for_match(final)
    if not a or not b:
        return False
    if a == b or b.startswith(a) and len(b.split()) - len(a.split()) <= 3:
        return True
    return SequenceMatcher(None, a, b).ratio() >= _SPECULATION_MATCH_RATIO


async def _events_from_queue(queue: "asyncio.Queue"):
    """
    Replay a speculative generation as the same event stream stream_reply
    produces, so _reply cannot tell the difference.

    Pieces already generated come straight out; the rest arrive as they
    are written. None is the producer's end marker.
    """
    while True:
        event = await queue.get()
        if event is None:
            return
        yield event


@dataclass(slots=True)
class _Speculation:
    """A reply generated against a partial transcript, waiting to be confirmed."""

    text: str
    queue: "asyncio.Queue"
    task: asyncio.Task


# Plivo Stream audio is 8 kHz mu-law: one byte per sample.
_MULAW_BYTES_PER_SECOND = 8000
_PLAYBACK_MARGIN_SECONDS = 0.5

# A caller asking for a person - the same test every channel uses (shared/team/requests.py). A person word alone
# ("team size", "manager ka naam") or a bank "transfer" never counts, so an ordinary question does not hand the
# call over.
_PERSON_REQUEST = team_requests.PERSON_REQUEST
_CONTACT_REQUEST = team_requests.CONTACT_REQUEST

# A listener's "hmm / haan / ok" while the agent talks is not an interruption. In Devanagari too: a call's
# speech-to-text writes Hindi in Devanagari, so "हाँ" and "ठीक है" are what actually arrives. Words that mean
# "stop" - ruko, nahi, wait, ek minute, suniye - are deliberately NOT here: they always interrupt.
_BACKCHANNEL = frozenset({
    "haan", "han", "ha", "haa", "ji", "haanji", "hmm", "hm", "hmmm", "mm", "ok", "okay", "okk", "achha", "acha",
    "accha", "theek", "thik", "hai", "yes", "yeah", "yep", "right", "sure", "oh", "bilkul", "sir", "madam",
    "हाँ", "हां", "हा", "जी", "हम्म", "हम", "अच्छा", "ठीक", "है", "ओके", "बिल्कुल", "सर",
})
# What someone says when they pick up an outbound call - answered by the opening line itself.
_PICKUP_WORDS = _BACKCHANNEL | frozenset({
    "hello", "helo", "hallo", "hi", "boliye", "bolo", "kaun", "bol", "raha", "rahe", "rahi", "who", "is", "this",
    "speaking", "हेलो", "हैलो", "बोलिए", "बोलो", "कौन", "बोल", "रहा", "रहे", "रही",
})
# Partial text that mostly repeats what the agent is saying right now is the agent's own voice coming back through a
# speakerphone, not the caller. A finished sentence is only thrown away when it repeats the agent almost word for
# word - "kal 4 baje nahi" shares words with "kal 4 baje ka slot hai" and is a real answer.
_ECHO_OVERLAP = 0.6
_ECHO_OVERLAP_FINAL = 0.85
# Words that mean "stop / no" - never mistaken for an echo or a listener's "haan".
_STOP_WORDS = frozenset({
    "ruko", "rukiye", "ruk", "nahi", "nahin", "nhi", "no", "wait", "stop", "minute", "suniye", "suno", "sunie",
    "रुको", "रुकिए", "नहीं", "नही", "सुनिए", "सुनो", "मिनट",
})

# Quiet line: ask once, then end the call rather than keep a dead line (and its cost) open.
_IDLE_PROMPT_AFTER = 20.0
_IDLE_HANGUP_AFTER = 15.0
_MAX_CALL_SECONDS = 20 * 60
_WATCH_TICK = 2.0
# A scripted call that has said its closing thank-you ends after the person stays quiet this long.
_SCRIPTED_END_QUIET = 2.0


def _words(text: str) -> list[str]:
    """Words split on spaces - \\w alone breaks Devanagari at its vowel signs ("हाँ" is not one \\w run)."""
    return re.sub(r"[^\w\s\u0900-\u097F']", " ", (text or "").lower()).split()


def _is_backchannel(text: str) -> bool:
    words = _words(text)
    return 0 < len(words) <= 3 and all(w in _BACKCHANNEL for w in words)


def _is_pickup(text: str) -> bool:
    words = _words(text)
    return 0 < len(words) and all(w in _PICKUP_WORDS for w in words)


async def _single_chunk(text: str):
    """Wrap one fixed string (the greeting) as the one-item stream speak() expects."""
    yield text


def _voice_change(first) -> "ai_actions.Proposal | None":
    """The change a call's reply header asked for, if any (SYSTEM_STREAM's CANCEL_BOOKING=, MOVE_FROM= ... lines)."""
    if first.move_from and first.move_to:
        return ai_actions.Proposal("reschedule_booking", booking_at=first.move_from, new_at=first.move_to)
    if first.cancel_booking:
        return ai_actions.Proposal("cancel_booking", booking_at=first.cancel_booking)
    if first.cancel_token:
        return ai_actions.Proposal("cancel_token")
    if first.cancel_order:
        return ai_actions.Proposal(
            "cancel_order", order_number=None if first.cancel_order.lower() == "latest" else first.cancel_order,
        )
    if first.order_lines:
        return ai_actions.Proposal("take_order", lines=list(first.order_lines), payment=first.pay)
    return None


@dataclass(slots=True)
class Turn:
    role: str  # "caller" | "agent"
    text: str
    complete: bool = True  # False when cut off by barge-in


@dataclass(slots=True)
class CallPipeline:
    """
    Holds one call's state. Fed transcripts and audio; drives the reply.

    Every I/O boundary is a plain async callable, injected rather than opened
    here - that is what makes the barge-in logic testable without a live
    Plivo or Sarvam connection.
    """

    route: VoiceRoute
    caller_phone: str
    provider_call_id: str
    send_audio: SendAudio
    send_clear: SendClear
    # Takes a STREAM of text pieces, not one string - a reply is spoken
    # sentence by sentence as Claude generates it, so TTS can start on the
    # first sentence while later ones are still being decided. The greeting
    # (a fixed string known instantly) uses the same path via
    # _single_chunk(), rather than keeping a second, one-shot code path.
    speak: Callable[["asyncio.AsyncIterator[str]"], "asyncio.AsyncIterator[bytes]"]
    db: AsyncSession
    call_row_id: uuid.UUID | None = None
    # Set only for an outbound campaign call (see outbound.py) - the
    # AI-drafted line explaining why KROVA is calling, spoken instead of
    # route.greeting. None (the default) preserves inbound behaviour
    # exactly: every existing call still opens with route.greeting.
    opening_line: str | None = None
    # "customer" (default) is every existing call, unchanged. "owner" is
    # set only when the caller's number matched Business.owner_phone (see
    # relay.py) - _reply() branches to _owner_reply() instead, which never
    # touches booking/escalation-transfer/customer identity at all.
    # "scripted" is set when the outbound call came from a CallCampaign
    # with a CallScript attached - _reply() branches to _scripted_reply()
    # instead, working through scripted_context.questions. Unlike "owner",
    # a scripted call has a real Customer and IS persisted through
    # ingest() normally - only the reply loop differs.
    # An outbound call's opening line as a stream rather than a finished
    # string. Set instead of opening_line wherever the line can be
    # generated live (relay.py's adhoc branch today): the caller hears the
    # first sentence while Claude is still writing the rest, instead of
    # waiting out the whole generation in silence before synthesis even
    # starts. opening_line stays for the paths that already know their
    # line up front (a CallScript's fixed intro).
    opening_stream: "Callable[[], asyncio.AsyncIterator[str]] | None" = None
    mode: str = "customer"
    # Set only alongside mode="scripted" - see shared/ai/context.py's
    # ScriptedContext.
    scripted_context: "agent_context.ScriptedContext | None" = None
    # The CallScript row this call is running, if any - carried here so
    # relay.py can pass it through to _analyze_call once the call ends,
    # for the post-call structured extraction
    # (shared/ai/call_script_extract.py).
    call_script_id: uuid.UUID | None = None
    # What the AI is told about the number this caller rang ("this is the sales line ..."), set by relay.py for
    # inbound customer calls only. See shared/channels/voice/line_profile.py.
    line_note: str | None = None

    history: list[dict] = field(default_factory=list)
    turns: list[Turn] = field(default_factory=list)
    customer_id: uuid.UUID | None = None
    # What Sarvam's STT actually heard the caller speaking, not what the
    # business's connection was configured for - a caller code-mixing
    # Hindi and English should get a reply spoken back the same way, not
    # forced into whatever language_code the connection happened to default
    # to. Read by relay.py's speak() closure; falls back to route.language
    # until the first final transcript reports one.
    detected_language: str | None = None
    _reply_task: asyncio.Task | None = field(default=None, repr=False)
    _spoken_chars: int = 0
    # True only while an OUTBOUND call's opening line is still being
    # spoken. On an outbound call the person who picks up says "hello?"
    # before anything else - that is simply how answering a phone works -
    # and without this that first word barge-in-cancelled the opening line
    # every single time, so the caller heard silence and hung up.
    # Confirmed on a real call: ClearedAudio fired the same second the
    # call started and no TTS chunk was ever produced. Inbound greetings
    # are deliberately NOT protected: there the caller dialled in and is
    # listening, and talking over the greeting really does mean "skip it".
    _opening_protected: bool = False
    _speculation: "_Speculation | None" = field(default=None, repr=False)
    _speculation_timer: asyncio.Task | None = field(default=None, repr=False)
    # Built once per call, then reused with only its conversation half
    # refreshed - see _call_context.
    _context_cache: "agent_context.AgentContext | None" = field(default=None, repr=False)
    # A change KROVA just asked the caller to confirm (shared/ai/actions.py) and the exact question it spoke - a
    # "yes" as the very next thing they say does this saved change, never what the model says then.
    _pending_change: dict | None = field(default=None, repr=False)
    _pending_question: str | None = field(default=None, repr=False)
    # The caller's own turn, for source_message_ids on a booking made from
    # it - an AI-mediated booking must cite the conversation that
    # authorised it, the same rule book.py enforces for every channel.
    _last_inbound_message_id: uuid.UUID | None = None
    # Closes the Stream websocket. Set by the relay. A live transfer only runs
    # once the stream has ended (keepCallAlive waits for it), so the handover
    # needs this, not just the Plivo request.
    end_stream: "Callable[[], object] | None" = None
    # Audio handed to Plivo for the line being spoken, so the wait before a
    # transfer matches how long the line actually plays.
    _audio_bytes_sent: int = 0
    _audio_started_at: float | None = field(default=None, repr=False)
    # When the audio already handed to Plivo finishes playing to the caller. The agent's reply is generated and sent
    # far faster than it is heard, so "the reply task finished" says nothing about whether the caller can still hear
    # it - this does, and it is what barge-in, the idle timer and the record of what was heard go by.
    _playing_until: float = field(default=0.0, repr=False)
    _reply_audio_start: float | None = field(default=None, repr=False)
    _reply_audio_seconds: float = 0.0
    # A sentence the person said over an outbound call's opening line - answered once the line has played.
    _opening_heard: str | None = None
    # Serialises the "store the caller's turn, start the reply" step. Transcripts are
    # now handled concurrently so a caller can interrupt, and two of them must never
    # use the one database session at the same moment.
    _turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # Said once per call: the same promise twice in a row is what made the agent sound broken.
    _followup_told: bool = False
    _person_ask_told: bool = False
    _no_customer_count: int = 0
    _last_activity: float = field(default_factory=time.monotonic, repr=False)
    _idle_prompted: bool = False
    # Bumped whenever the caller speaks - a pending "end after the thank-you" stands down if it changed.
    _close_gen: int = 0
    _end_task: "asyncio.Task | None" = field(default=None, repr=False)
    _started_at: float = field(default_factory=time.monotonic, repr=False)

    async def start(self) -> None:
        """Greet the caller. The first thing anyone hears on the call."""
        if self.mode == "owner":
            # route.greeting is the customer-facing "thank you for calling"
            # line - wrong register for the business's own owner.
            await self._say_stream(
                _single_chunk("Hi, this is KROVA. What would you like to know?"),
                record=True,
            )
            return
        if self.mode == "announce":
            # A message-only campaign call (shared/channels/voice/announce.py): say the business's message, let it play
            # out, hang up. Nothing the person says is answered - see on_transcript.
            self._opening_protected = True
            try:
                await self._say_stream(_single_chunk(self.opening_line or ""), record=True)
                await self._wait_for_line_playback()
            finally:
                self._opening_protected = False
            if self.end_stream is not None:
                await self.end_stream()
            return
        if self.opening_stream is not None or self.opening_line:
            self._opening_protected = True
            try:
                chunks = (
                    self.opening_stream()
                    if self.opening_stream is not None
                    else _single_chunk(self.opening_line or "")
                )
                await self._say_stream(chunks, record=True)
            finally:
                self._opening_protected = False
            heard, self._opening_heard = self._opening_heard, None
            if heard:
                # "Abhi busy hoon" said over the opening line is answered once the line has finished playing -
                # never dropped, and never cutting the line short.
                await self._wait_until_heard()
                await self._handle_utterance(heard)
            return
        greeting = self.route.greeting
        if self.mode == "customer":
            prompt = keypad_menu.spoken_prompt(self.route.keypad_menu, self.route.language)
            if prompt:
                greeting = f"{greeting} {prompt}"
        await self._say_stream(_single_chunk(greeting), record=True)

    async def on_transcript(self, text: str, *, is_final: bool, language: str | None = None) -> None:
        """
        A piece of caller speech arrived.

        Partial transcripts are used only to detect that the caller has
        started talking again - which is what triggers barge-in - never to
        drive a reply. Only a final transcript is answered.
        """
        if not text.strip():
            return
        if self.mode == "announce":
            return  # a message-only call never answers - it says its message and hangs up
        self._last_activity = time.monotonic()
        self._idle_prompted = False
        self._close_gen += 1

        # An outbound call's opening line is why the call was placed at
        # all - it has to be heard. Ignoring the caller's speech outright
        # (rather than only skipping the barge-in) matters: letting
        # _handle_utterance run here would start a second reply task over
        # the top of the opening line, which is exactly the interleaved-
        # audio bug relay.py's own comment says tracking the greeting as
        # _reply_task was added to fix. A "hello" carries nothing worth
        # answering anyway; the caller's next turn is handled normally.
        if self._opening_protected:
            if is_final:
                # "Hello?" when picking up is answered by the line itself. But a short "haan" near the end of a line
                # that asks something ("...kya aap kal aa sakte hain?") is the answer, and is kept.
                answering = self._awaiting_answer() and self._heard_fraction(time.monotonic()) >= 0.6
                if answering or not _is_pickup(text):
                    self._opening_heard = text.strip()
            return

        # Only a final transcript's language is trusted - a partial can
        # report a different, unsettled guess before more audio arrives
        # (e.g. flickering en-IN then correcting to hi-IN as a Hindi
        # sentence continues), and unlike partial text (explicitly never
        # used to drive a reply, per this docstring), detected_language
        # DOES drive which language the reply is spoken in - so trusting a
        # partial guess here was the one place that rule wasn't actually
        # being followed, and a plausible source of a reply coming back in
        # the wrong language mid-call.
        if language and is_final:
            self.detected_language = language

        if self._audible():
            if not is_final:
                # Partial text only decides whether to stop talking. One stray word is more likely line noise than
                # the caller, so it takes two words - or a word that means stop - to cut the agent off; a one-word
                # question ("kitne?") still stops it when its final arrives.
                words = _words(text)
                if _is_backchannel(text) or self._is_echo(text):
                    return
                if len(words) < 2 and not any(w in _STOP_WORDS for w in words):
                    return
                await self._barge_in(heard_by=text.strip())
            elif _is_backchannel(text):
                if not self._awaiting_answer():
                    return  # a listener's "haan" while the agent talks
                # "Haan ji" over the end of a question is the answer: let the question finish, then take it.
                await self._wait_until_heard()
            elif self._echo_overlap(text) >= _ECHO_OVERLAP_FINAL:
                return  # the agent's own line, heard back almost word for word
            else:
                await self._barge_in(heard_by=text.strip())

        if is_final:
            # Ground truth for diagnosing a "repeats itself / doesn't
            # listen" report: this is every final transcript the pipeline
            # ever acted on, call-tagged. If a future occurrence shows the
            # same text logged here turn after turn, the fault is upstream
            # (Sarvam/Plivo audio never actually changing); if this text
            # visibly changes but _say_stream's own log line keeps
            # producing the same reply, the fault is in agent_module/
            # context instead - this one line is what turns "it happened
            # again" into a provable root cause instead of another guess.
            logger.info(
                "voice turn call=%s turn=%d heard: %s",
                self.provider_call_id, len(self.turns) + 1, said(text),
            )
            await self._handle_utterance(text.strip())
        else:
            self._arm_speculation(text.strip())

    def _arm_speculation(self, partial: str) -> None:
        """
        Start writing a reply to a partial transcript that has stopped
        growing, before the STT declares the turn over.

        Sarvam holds a turn open for silence_duration_ms (500ms) after the
        caller actually stops talking, and only then emits speech_end and
        a final transcript - measured 74ms apart, so essentially all of
        that half second is dead time we cannot see from here. Meanwhile
        Claude's own time to first token is around 700ms. Run end to end
        that is roughly 1.2s of silence before a single word is spoken
        back; started against the last partial instead, most of the
        generation happens inside the window the caller is already
        waiting through.

        The safety property that makes this sound rather than reckless:
        a speculative reply is never spoken. It is generated into a queue
        and only played once the final transcript arrives and matches what
        was speculated on - see _handle_utterance. A mismatch (the caller
        carried on talking) throws the work away and answers the real
        thing, costing a wasted Haiku call and nothing else.
        """
        if not _SPECULATION_ENABLED or self.mode != "customer":
            return
        if self.customer_id is None or not partial:
            return
        if self._speculation_timer is not None:
            self._speculation_timer.cancel()
        self._speculation_timer = asyncio.create_task(self._speculate_after_pause(partial))

    async def _speculate_after_pause(self, partial: str) -> None:
        """
        Wait out a short pause in the partials, then speculate on the last
        one. Rearmed by every new partial, so a caller still mid-sentence
        keeps pushing this back and only the text they actually finished
        on is ever generated against - one wasted call per turn at worst,
        not one per word.
        """
        try:
            await asyncio.sleep(_SPECULATION_PAUSE_SECONDS)
        except asyncio.CancelledError:
            return

        self._discard_speculation()
        queue: asyncio.Queue = asyncio.Queue()
        self._speculation = _Speculation(
            text=partial,
            queue=queue,
            task=asyncio.create_task(self._run_speculation(partial, queue)),
        )

    async def _run_speculation(self, partial: str, queue: asyncio.Queue) -> None:
        """
        Generate against a partial into a queue, speaking nothing.

        Pushes the same pieces _reply's own speaking path consumes, then a
        None sentinel so a reader knows the reply ended rather than
        stalled. Any failure is swallowed into the sentinel too: a
        speculative miss must never surface as an error on a live call,
        it just means the real path does the work itself.
        """
        try:
            # Not appended to self.history: a customer reply is built from self.turns,
            # and popping a shared list from a background task removed the real
            # turn that had been appended in the meantime.
            context = await self._call_context()
            context.recent = context.recent + [
                {"direction": "inbound", "channel": "voice", "text": partial}
            ]
            events = agent_module.stream_reply(context)
            async for ev in events:
                await queue.put(ev)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("speculative reply failed - the real turn will generate its own")
        finally:
            await queue.put(None)

    def _discard_speculation(self) -> None:
        if self._speculation is not None:
            self._speculation.task.cancel()
            self._speculation = None

    def _take_speculation(self, final_text: str) -> "_Speculation | None":
        """
        The in-flight speculation, if it was written against what the
        caller actually ended up saying.

        Compared on normalised text rather than exactly: an STT's final
        transcript routinely differs from its last partial only by
        punctuation or capitalisation, and throwing away a good generation
        over a comma would defeat the point. Anything more different than
        that is a real mismatch and is discarded.
        """
        spec, self._speculation = self._speculation, None
        if spec is None:
            return None
        if not _same_utterance(spec.text, final_text):
            logger.info(
                "speculative reply discarded - caller said something else (%r vs %r)",
                spec.text, final_text,
            )
            spec.task.cancel()
            return None
        return spec

    async def _call_context(self) -> "agent_context.AgentContext":
        """
        The agent's context for this turn, built once per call rather than
        once per turn.

        agent_context.build() is a real pile of queries - the business, its
        DNA, its whole knowledge base, this customer, their commitments,
        plus a per-vertical query and, for a scheduling business, a
        per-doctor availability lookup. None of that can change while one
        phone call is in progress, but it was being re-run before every
        single reply, on the one path where the caller is listening to
        silence while it happens.

        What does change each turn is the conversation, and the live call
        already has that in memory (self.history) rather than needing to
        read it back out of the database - the turns are appended there as
        they happen, by _handle_utterance and _say_stream.

        Deliberately not refreshed mid-call: a stale slot list is already
        harmless, because booking.try_book_from_agent re-checks real
        availability at the moment of booking rather than trusting whatever
        the context said (see its own note on that), so the worst case is
        the agent offering a time that booking then declines - exactly what
        already happens when a slot is taken during a call.
        """
        if self._context_cache is None:
            self._context_cache = await agent_context.build(
                self.route.business_id, self.customer_id, self.db
            )
            if self._context_cache.customer_summary and voice_guard.has_record_claim(
                self._context_cache.customer_summary
            ):
                self._context_cache.customer_summary = None
            self._context_cache.line_note = self.line_note
            agent_context.allow_actions(
                self._context_cache, await self.db.get(Business, self.route.business_id), "voice",
            )
        # A call answers from this call alone, as it always has - earlier text conversations stay out of it.
        self._context_cache.earlier = []
        # The turns as this call has actually heard them, in the shape
        # AgentContext.recent already uses.
        self._context_cache.recent = [
            {
                "direction": "inbound" if t.role == "caller" else "outbound",
                "channel": "voice",
                "text": t.text,
            }
            for t in self.turns
            if t.text.strip()
        ]
        return self._context_cache

    def _audible(self) -> bool:
        """The caller can still hear the agent: a reply is being made, or its audio is still playing."""
        running = self._reply_task is not None and not self._reply_task.done()
        return running or time.monotonic() < self._playing_until

    def _echo_overlap(self, text: str) -> float:
        """How much of what was heard repeats the agent's current line, 0 to 1 - 0 when it says stop or no."""
        agent = next((t.text for t in reversed(self.turns) if t.role == "agent"), "")
        said, theirs = set(_words(agent)), _words(text)
        if len(theirs) < 2 or not said or any(w in _STOP_WORDS for w in theirs):
            return 0.0
        return sum(1 for w in theirs if w in said) / len(theirs)

    def _is_echo(self, text: str) -> bool:
        """Partial text that mostly repeats the agent's current sentence - its own voice through a speakerphone."""
        return self._echo_overlap(text) >= _ECHO_OVERLAP

    def _awaiting_answer(self) -> bool:
        """The agent's line asks something - a question, or a change waiting for "haan" - so a short yes is an answer."""
        agent = next((t.text for t in reversed(self.turns) if t.role == "agent"), "")
        return self._pending_change is not None or "?" in agent[-40:]

    async def _wait_until_heard(self) -> None:
        """Hold until the audio already sent has finished playing."""
        remaining = self._playing_until - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(remaining)

    def _heard_fraction(self, now: float) -> float:
        """How much of the current reply's audio the caller has actually heard, 0 to 1, by the clock."""
        if self._reply_audio_start is None or self._reply_audio_seconds <= 0:
            return 1.0
        return max(0.0, min(1.0, (now - self._reply_audio_start) / self._reply_audio_seconds))

    async def _barge_in(self, heard_by: str | None = None) -> None:
        """
        The caller started talking while the agent was still speaking.

        Order matters: silence Plivo first, so nothing more plays while the
        rest of this unwinds, then stop paying for a generation nobody will
        hear - including any speculative one, which is answering a question
        the caller has now talked over.
        """
        now = time.monotonic()
        was_playing = now < self._playing_until
        fraction = self._heard_fraction(now)
        # What the caller heard, by the clock - set before the reply is cancelled so the turn it stores on its way out
        # is this much, not everything that was already sent.
        last_agent = self.turns[-1] if self.turns and self.turns[-1].role == "agent" else None
        if last_agent is not None and fraction < 1.0:
            self._spoken_chars = min(self._spoken_chars or len(last_agent.text), int(len(last_agent.text) * fraction))
        await self.send_clear()
        self._playing_until = 0.0
        if heard_by is not None:
            logger.info(
                "voice barge-in call=%s after=%.2fs of %.2fs heard=%.0f%% still_playing=%s by=%s",
                self.provider_call_id, now - (self._reply_audio_start or now), self._reply_audio_seconds,
                fraction * 100, was_playing, said(heard_by[:60]),
            )

        if self._speculation_timer is not None:
            self._speculation_timer.cancel()
            self._speculation_timer = None
        self._discard_speculation()

        if self._reply_task is not None and self._reply_task is not asyncio.current_task():
            self._reply_task.cancel()
            try:
                await self._reply_task
            except asyncio.CancelledError:
                pass
            self._reply_task = None
            # Cancelling mid-flush/commit leaves the shared session in a
            # rolled-back-but-not-cleared state - confirmed on a real call,
            # where the NEXT _store_turn on this same session raised
            # PendingRollbackError and silently dropped a turn. One session
            # lives for the whole call, so a cancellation anywhere in it has
            # to leave the session clean for whatever runs next.
            try:
                await self.db.rollback()
            except Exception:
                logger.exception("failed to clear session state after barge-in cancel")

        # The agent's turn is on record as whatever fraction was actually
        # spoken before it was cut off, not the sentence it never finished -
        # so the next turn reasons from what the caller heard.
        if last_agent is not None and fraction < 1.0:
            # Nothing heard yet still has to be said so: the next reply must not assume the caller heard it.
            spoken = last_agent.text[: int(len(last_agent.text) * fraction)].strip() or "(interrupted before it was heard)"
            if self.history and self.history[-1]["role"] == "assistant":
                self.history[-1]["content"] = spoken
            last_agent.text = spoken

    async def _handle_utterance(self, text: str) -> None:
        """Store what the caller said, then generate and speak a reply."""
        if self._speculation_timer is not None:
            self._speculation_timer.cancel()
            self._speculation_timer = None
        # Claimed before anything below can await: whatever was already
        # being written against this caller's last partial is either the
        # answer to what they actually said, or wasted work to discard.
        speculation = self._take_speculation(text)

        async with self._turn_lock:
            # A second utterance can arrive while the first is still being answered:
            # stop that reply before starting this one, never run two at once.
            if self._reply_task is not None and not self._reply_task.done():
                await self._barge_in()

            self.turns.append(Turn(role="caller", text=text))
            self.history.append({"role": "user", "content": text})

            if self.mode != "owner":
                # An owner call is not persisted through ingest() - see
                # context.py's OwnerContext docstring on why: ingest() resolves
                # a Customer from caller_phone, and the owner's own number must
                # never become a Customer row. self.history above already
                # carries this call's conversation in memory, which is what
                # _owner_reply()/stream_owner_reply() actually read from.
                await self._store_turn(direction=Direction.inbound, text=text)

            task = asyncio.create_task(
                self._reply(started_at=time.monotonic(), speculation=speculation)
            )
            self._reply_task = task
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _reply(
        self, *, started_at: float | None = None, speculation: "_Speculation | None" = None,
    ) -> None:
        """
        Ask the agent what to say, speaking each sentence as it is decided.

        Uses agent_module.stream_reply, not draft_reply: a live call cannot
        wait for a whole JSON tool-call to finish (action, message,
        reasoning, gap, confidence, in that order) before it can even start
        speaking - the reasoning/gap/confidence generated AFTER the message
        was pure added latency nobody heard the benefit of. Streaming plain
        text instead means the first sentence can reach Sarvam the instant
        Claude finishes writing it.

        escalate is the case worth reading carefully. On text channels it
        means "queue this for a person, the customer hears nothing yet" -
        correct there, since someone can pick it up in an hour. A live call
        has nobody to hand off to mid-conversation: silence is not neutral,
        it sounds like the line dropped. So escalate here still speaks -
        honestly, naming what it does not know rather than guessing - and
        records the gap the same way a text escalation does, so the
        business's knowledge still compounds even though nothing was queued.
        """
        if self.mode == "owner":
            # An owner call has no Customer row at all (see relay.py) -
            # self.customer_id is never set for it, so this has to branch
            # before the check below, not after.
            await self._owner_reply()
            return

        if self.mode == "scripted" and self.scripted_context is not None:
            await self._scripted_reply()
            return

        # An emergency is told where to get help before anything else, then put through to the team if anyone can
        # take it (shared/care/emergency.py) - never the "someone will follow up" line an escalation speaks.
        if await self._answer_emergency():
            return

        if self.customer_id is None:
            # Saving the caller's turn failed. Silence sounds like a dead line, so say so.
            logger.warning("reply requested with no resolved customer")
            self._no_customer_count += 1
            if self._no_customer_count >= 3:
                await self._say_goodbye(
                    "I'm sorry, I'm having trouble on my side. Please call back in a few minutes."
                )
                return
            await self._say_stream(
                _single_chunk("Sorry, I missed that. Could you say it once more?"), record=False,
            )
            return

        # A caller who asks for a person gets the transfer straight away, not
        # whenever the model happens to choose escalate. Before this, "team se
        # baat karni hai" was answered by the AI as text and nothing transferred.
        if self._caller_asked_for_person():
            targets = await self._transfer_targets()
            if targets:
                await self.request_transfer(targets=targets)
            else:
                await self._person_asked_without_transfer()
            return

        t_context = time.monotonic()
        if speculation is not None:
            # Already generating - possibly already finished - against
            # exactly what the caller said, started while the STT was
            # still holding the turn open. Read it instead of asking the
            # same question again.
            events = _events_from_queue(speculation.queue)
            logger.info(
                "voice latency call=%s using speculative reply", self.provider_call_id,
            )
        else:
            context = await self._call_context()
            events = agent_module.stream_reply(context)
        t_stream_start = time.monotonic()
        if started_at is not None:
            logger.info(
                "voice latency call=%s context=%.2fs",
                self.provider_call_id,
                t_stream_start - t_context,
            )

        try:
            first = await events.__anext__()
        except StopAsyncIteration:
            logger.warning("stream_reply produced no events at all")
            return

        action = first.action if isinstance(first, agent_module.ReplyStart) else "escalate"

        # The model heard a request for a person the word check missed ("kisi asli aadmi se baat karao"): the same
        # hand-over as above.
        if isinstance(first, agent_module.ReplyStart) and first.wants_person:
            async for _ in events:
                pass
            logger.info("caller asked for a person (model) call=%s", self.provider_call_id)
            targets = await self._transfer_targets()
            if targets:
                await self.request_transfer(targets=targets)
            else:
                await self._person_asked_without_transfer()
            return

        # A "yes" to a change KROVA just asked about is done here whatever the model chose; a new change it asked
        # for is confirmed first (shared/ai/actions.py).
        if await self._handle_change(first, events):
            return

        if action == "no_action":
            async for _ in events:
                pass
            return

        if action == "escalate":
            gap: str | None = None
            cost_paise = 0
            async for ev in events:
                if isinstance(ev, agent_module.ReplyDone):
                    gap = ev.gap
                    cost_paise = ev.cost_paise
            usage.record(
                business_id=self.route.business_id,
                event_type=UsageEventType.ai_reply_generated,
                channel="voice",
                quantity=1,
                unit="call",
                krova_cost_paise=cost_paise,
                source_type="call",
                source_id=self.call_row_id,
                db=self.db,
            )
            await agent_module.notify_escalation(
                self.route.business_id, reason=gap or "needs review",
                customer_id=self.customer_id, channel="voice", db=self.db,
                request_summary=self._caller_summary(),
            )
            if gap:
                await agent_module.record_gap(self.route.business_id, gap, self.db)
            if self.call_row_id is not None:
                call_row = await self.db.get(Call, self.call_row_id)
                if call_row is not None:
                    call_row.escalated = True
                    call_row.escalation_reason = gap

            await self._say_stream(_single_chunk(self._followup_line(gap)), record=True)
            return

        if first.book_slot:
            business = await self.db.get(Business, self.route.business_id)
            customer = await self.db.get(Customer, self.customer_id)
            appointment = None
            if business is not None and customer is not None and self._last_inbound_message_id is not None:
                appointment = await scheduling_booking.try_book_from_agent(
                    self.db,
                    book_slot=first.book_slot,
                    book_doctor=first.book_doctor,
                    book_property=first.book_property,
                    business=business,
                    customer=customer,
                    intake_channel=IntakeChannel.voice,
                    source_message_ids=[self._last_inbound_message_id],
                )
            if appointment is None:
                # The reply already generated for this turn most likely
                # assumes success ("you're all set for 3pm!") - speaking it
                # would be exactly the invented-fact problem the whole agent
                # exists to avoid, same reasoning respond.py's own booking
                # path follows for text. Drain the rest of the stream
                # unspoken and say something honest instead.
                async for _ in events:
                    pass
                logger.info(
                    "voice booking failed call=%s book_slot=%s, speaking fallback instead",
                    self.provider_call_id, first.book_slot,
                )
                if self.call_row_id is not None:
                    call_row = await self.db.get(Call, self.call_row_id)
                    if call_row is not None:
                        call_row.escalated = True
                        call_row.escalation_reason = f"Could not book {first.book_slot}"
                await agent_module.notify_escalation(
                    self.route.business_id, reason=f"Could not book {first.book_slot}",
                    customer_id=self.customer_id, channel="voice", db=self.db,
                )
                await self._say_stream(
                    _single_chunk(
                        "I wasn't able to lock in that exact time - let me "
                        "have someone confirm the details with you."
                    ),
                    record=True,
                )
                return
            logger.info(
                "voice booking succeeded call=%s appointment=%s",
                self.provider_call_id, appointment.id,
            )

        if first.book_token:
            business = await self.db.get(Business, self.route.business_id)
            customer = await self.db.get(Customer, self.customer_id)
            queue_entry = None
            if business is not None and customer is not None and self._last_inbound_message_id is not None:
                queue_entry = await queue_booking.try_book_token_from_agent(
                    self.db,
                    book_token=first.book_token,
                    business=business,
                    customer=customer,
                    intake_channel=IntakeChannel.voice,
                    source_message_ids=[self._last_inbound_message_id],
                )
            if queue_entry is None:
                # Same reasoning as the book_slot branch above - the reply
                # already generated for this turn most likely assumes
                # success ("you're #12 in line!"). Drain the rest of the
                # stream unspoken and say something honest instead.
                async for _ in events:
                    pass
                logger.info(
                    "voice token booking failed call=%s book_token=%s, speaking fallback instead",
                    self.provider_call_id, first.book_token,
                )
                if self.call_row_id is not None:
                    call_row = await self.db.get(Call, self.call_row_id)
                    if call_row is not None:
                        call_row.escalated = True
                        call_row.escalation_reason = f"Could not add to {first.book_token} queue"
                await agent_module.notify_escalation(
                    self.route.business_id, reason=f"Could not add to {first.book_token} queue",
                    customer_id=self.customer_id, channel="voice", db=self.db,
                )
                await self._say_stream(
                    _single_chunk(
                        "I wasn't able to add you to that queue right now - let "
                        "me have someone confirm the details with you."
                    ),
                    record=True,
                )
                return
            logger.info(
                "voice token booking succeeded call=%s entry=%s",
                self.provider_call_id, queue_entry.id,
            )

        if first.requested_service and self.call_row_id is not None:
            # Not a booking attempt - just a record of what the caller
            # asked for, so a business's own automation rule can react to
            # it once the call ends (call.completed's own context dict -
            # see relay.py's _analyze_call). Overwritten by a later turn
            # if the caller mentions something else; the reply for this
            # turn still gets spoken normally below, same as any other
            # reply.
            call_row = await self.db.get(Call, self.call_row_id)
            if call_row is not None:
                call_row.requested_service = first.requested_service

        reply_cost = {"paise": 0}

        async def reply_text_chunks():
            async for ev in events:
                if isinstance(ev, agent_module.ReplyChunk):
                    yield ev.text
                elif isinstance(ev, agent_module.ReplyDone):
                    reply_cost["paise"] = ev.cost_paise

        if started_at is not None:
            t_first_event = time.monotonic()
            logger.info(
                "voice latency call=%s time-to-action=%.2fs (utterance-to-action=%.2fs)",
                self.provider_call_id,
                t_first_event - t_stream_start,
                t_first_event - started_at,
            )

        await self._say_stream(reply_text_chunks(), record=True)
        usage.record(
            business_id=self.route.business_id,
            event_type=UsageEventType.ai_reply_generated,
            channel="voice",
            quantity=1,
            unit="call",
            krova_cost_paise=reply_cost["paise"],
            source_type="call",
            source_id=self.call_row_id,
            db=self.db,
        )

    async def _owner_reply(self) -> None:
        """
        The owner voice interface's reply loop - agent_module.
        stream_owner_reply's counterpart to _reply() above, much simpler:
        no booking, no customer-escalation transfer, no gap-recording,
        since none of that applies to an owner asking about their own
        ledger. self.history (not a DB-refreshed AgentContext.recent, the
        customer path's source) is what carries the conversation so far -
        see stream_owner_reply's own docstring for why.
        """
        context = await agent_context.build_owner(self.route.business_id, self.db)
        events = agent_module.stream_owner_reply(context, self.history)
        try:
            first = await events.__anext__()
        except StopAsyncIteration:
            logger.warning("stream_owner_reply produced no events at all")
            return

        action = first.action if isinstance(first, agent_module.ReplyStart) else "escalate"

        if action == "no_action":
            async for _ in events:
                pass
            return

        if action == "escalate":
            gap: str | None = None
            cost_paise = 0
            async for ev in events:
                if isinstance(ev, agent_module.ReplyDone):
                    gap = ev.gap
                    cost_paise = ev.cost_paise
            usage.record(
                business_id=self.route.business_id,
                event_type=UsageEventType.ai_reply_generated,
                channel="voice",
                quantity=1,
                unit="call",
                krova_cost_paise=cost_paise,
                source_type="call",
                source_id=self.call_row_id,
                db=self.db,
            )
            spoken = (
                f"I don't have {gap} on hand right now."
                if gap
                else "I don't have enough to answer that from the ledger right now."
            )
            await self._say_stream(_single_chunk(spoken), record=True)
            return

        reply_cost = {"paise": 0}

        async def reply_text_chunks():
            async for ev in events:
                if isinstance(ev, agent_module.ReplyChunk):
                    yield ev.text
                elif isinstance(ev, agent_module.ReplyDone):
                    reply_cost["paise"] = ev.cost_paise

        await self._say_stream(reply_text_chunks(), record=True)
        usage.record(
            business_id=self.route.business_id,
            event_type=UsageEventType.ai_reply_generated,
            channel="voice",
            quantity=1,
            unit="call",
            krova_cost_paise=reply_cost["paise"],
            source_type="call",
            source_id=self.call_row_id,
            db=self.db,
        )

    def _scripted_close_line(self) -> str:
        """The polite goodbye when a scripted call ends early - in the opening line's language, never 'confusion'."""
        opening = self.opening_line or ""
        if any("\u0900" <= ch <= "\u097f" for ch in opening):
            return "कोई बात नहीं, आपके समय के लिए धन्यवाद।"
        if opening.startswith("Namaste"):
            return "Koi baat nahi, aapke samay ke liye dhanyavaad."
        return "No problem - thank you for your time."

    def _end_after_quiet(self) -> None:
        """
        After a scripted call's last line: once it has played, end the call when the person says nothing for
        _SCRIPTED_END_QUIET seconds. If they speak, this stands down and their words are answered as usual (a DONE
        reply then starts a fresh wait).
        """
        gen = self._close_gen

        async def wait_then_end() -> None:
            await self._wait_for_line_playback()
            heard_from = time.monotonic()
            while True:
                await asyncio.sleep(0.25)
                if self._close_gen != gen:
                    return
                if self._audible():
                    heard_from = time.monotonic()
                    continue
                if time.monotonic() - max(heard_from, self._last_activity) >= _SCRIPTED_END_QUIET:
                    logger.info("scripted call finished, ending call=%s", self.provider_call_id)
                    if self.end_stream is not None:
                        await self.end_stream()
                    return

        self._end_task = asyncio.create_task(wait_then_end())

    async def _scripted_reply(self) -> None:
        """
        A CallScript's reply loop - agent_module.stream_scripted_reply's
        counterpart to _reply() above. Same shape as _owner_reply (no
        booking, no transfer), but unlike an owner call this one has a
        real customer_id and IS persisted through ingest() normally -
        _handle_utterance/_say_stream's own mode check already only
        special-cases "owner", so nothing extra is needed here for that.
        """
        assert self.scripted_context is not None
        events = agent_module.stream_scripted_reply(self.scripted_context, self.history)
        try:
            first = await events.__anext__()
        except StopAsyncIteration:
            logger.warning("stream_scripted_reply produced no events at all")
            return

        action = first.action if isinstance(first, agent_module.ReplyStart) else "escalate"

        if action == "no_action":
            async for _ in events:
                pass
            return

        if action == "escalate":
            cost_paise = 0
            async for ev in events:
                if isinstance(ev, agent_module.ReplyDone):
                    cost_paise = ev.cost_paise
            usage.record(
                business_id=self.route.business_id,
                event_type=UsageEventType.ai_reply_generated,
                channel="voice",
                quantity=1,
                unit="call",
                krova_cost_paise=cost_paise,
                source_type="call",
                source_id=self.call_row_id,
                db=self.db,
            )
            await self._say_stream(_single_chunk(self._scripted_close_line()), record=True)
            self._end_after_quiet()
            return

        reply_cost = {"paise": 0}

        async def reply_text_chunks():
            async for ev in events:
                if isinstance(ev, agent_module.ReplyChunk):
                    yield ev.text
                elif isinstance(ev, agent_module.ReplyDone):
                    reply_cost["paise"] = ev.cost_paise

        await self._say_stream(reply_text_chunks(), record=True)
        if getattr(first, "done", False):
            self._end_after_quiet()
        usage.record(
            business_id=self.route.business_id,
            event_type=UsageEventType.ai_reply_generated,
            channel="voice",
            quantity=1,
            unit="call",
            krova_cost_paise=reply_cost["paise"],
            source_type="call",
            source_id=self.call_row_id,
            db=self.db,
        )

    async def _handle_change(self, first, events) -> bool:
        """
        Confirm-then-do for changes on a call (shared/ai/actions.py). True when this turn was handled here - the
        model's own words for it are drained unspoken and KROVA says the fixed confirmation or what happened.
        """
        from shared.team import language as lang

        last_caller = next((t.text for t in reversed(self.turns) if t.role == "caller"), "")
        last_agent = next((t.text for t in reversed(self.turns) if t.role == "agent"), "")
        saved, asked = self._pending_change, self._pending_question
        self._pending_change = self._pending_question = None
        business = await self.db.get(Business, self.route.business_id)
        customer = await self.db.get(Customer, self.customer_id) if self.customer_id else None
        if business is None or customer is None:
            return False

        if saved and asked and last_agent.strip() == asked.strip() and ai_actions.still_open(saved) \
                and ai_actions.affirmed(last_caller):
            async for _ in events:
                pass
            done = await ai_actions.carry_out(self.db, business=business, customer=customer, saved=saved, channel="voice")
            if not done.ok and done.problem:
                await self._mark_escalated(f"{saved.get('summary')}: {done.problem}")
            await self._say_stream(_single_chunk(done.say), record=True)
            return True

        is_reply = isinstance(first, agent_module.ReplyStart) and first.action == "reply"
        change = _voice_change(first) if is_reply else None
        wants_booking = is_reply and bool(first.book_slot or first.book_token)
        if change is None and not wants_booking:
            return False
        if change is None:
            if ai_actions.allowed(business, "book" if first.book_slot else "book_token", "voice"):
                return False
            change_label, problem = "book", "Caller wants to book - the AI may not book on calls (Settings)"
        elif not ai_actions.allowed(business, change.kind, "voice"):
            change_label = change.kind
            problem = f"Caller asked to {ai_actions.ACTIONS[change.kind][0].lower()} - not switched on for calls"
        else:
            plan = await ai_actions.plan(self.db, business=business, customer=customer, proposal=change)
            async for _ in events:
                pass
            if plan.ok:
                question = ai_actions.confirmation(plan, lang.detect(last_caller))
                self._pending_change, self._pending_question = ai_actions.pending(plan), question
                await self._say_stream(_single_chunk(question), record=True)
                return True
            await self._mark_escalated(plan.problem or "change not possible")
            await self._say_stream(_single_chunk(plan.say or self._followup_line(None)), record=True)
            return True
        logger.info("voice change %s not allowed call=%s", change_label, self.provider_call_id)
        async for _ in events:
            pass
        await self._mark_escalated(problem)
        await self._say_stream(_single_chunk(self._followup_line(None)), record=True)
        return True

    async def _mark_escalated(self, reason: str) -> None:
        if self.call_row_id is not None:
            call_row = await self.db.get(Call, self.call_row_id)
            if call_row is not None:
                call_row.escalated = True
                call_row.escalation_reason = reason[:500]
        await agent_module.notify_escalation(
            self.route.business_id, reason=reason, customer_id=self.customer_id, channel="voice", db=self.db,
            request_summary=self._caller_summary(),
        )

    def _followup_line(self, gap: str | None) -> str:
        """
        What to say when the agent cannot answer. The "someone will follow up" promise
        is made in full once; later gaps get a short acknowledgement, because the same
        sentence turn after turn is what made callers think the agent was stuck.
        """
        from shared.ai import hand_over_lines
        from shared.team import language as team_language

        last = next((t.text for t in reversed(self.turns) if t.role == "caller"), "")
        heard = team_language.from_voice(self.detected_language)
        said_in = heard if heard and heard != "english" else team_language.detect(last)
        local = hand_over_lines.told_again(said_in) if self._followup_told else hand_over_lines.told(said_in)
        if local:
            self._followup_told = True
            return local
        # A floor reason such as "needs a person: refund" is for staff, not for speech.
        topic = gap.strip() if gap else None
        if topic and (topic.lower().startswith("needs a person") or len(topic.split()) > 6):
            topic = None
        if self._followup_told:
            if topic:
                return f"I don't have {topic} either - I've noted it for the team. Is there anything else I can help with?"
            return "I've noted that for the team. Is there anything else I can help with?"
        self._followup_told = True
        if topic:
            return f"I don't have {topic} on hand right now, but I'll make sure someone follows up with you on that."
        return "I don't have enough to answer that properly, but I'll make sure someone follows up with you."

    async def _file_team_request(self, reason: str) -> None:
        """The caller wants a person and could not be put through - it goes to Talk to team (shared/team/requests.py)."""
        customer = await self.db.get(Customer, self.customer_id) if self.customer_id else None
        if customer is None:
            await agent_module.notify_escalation(
                self.route.business_id, reason=reason, customer_id=None, channel="voice", db=self.db,
                request_summary=self._caller_summary(),
            )
            return
        try:
            async with self.db.begin_nested():
                await team_requests.open_request(
                    self.db, business_id=self.route.business_id, customer=customer, channel="voice",
                    what=self._caller_summary() or reason,
                )
        except Exception:
            logger.exception("team request failed call=%s", self.provider_call_id)

    async def _answer_emergency(self) -> bool:
        """True when the caller's last words were an emergency and it was handled (shared/care/emergency.py)."""
        from shared.care import emergency

        last = next((t.text for t in reversed(self.turns) if t.role == "caller"), "")
        business = await self.db.get(Business, self.route.business_id) if self.db is not None else None
        phrase = emergency.detect(business, last)
        if not phrase:
            return False
        reason = emergency.reason(phrase)
        logger.warning("emergency on a call call=%s business=%s", self.provider_call_id, self.route.business_id)
        await self._mark_escalated(reason)
        try:
            await agent_module.notify_escalation(
                self.route.business_id, reason=reason, customer_id=self.customer_id, channel="voice", db=self.db,
                request_summary=self._caller_summary(),
            )
        except Exception:
            logger.exception("emergency alert failed call=%s", self.provider_call_id)
        self._audio_bytes_sent = 0
        self._audio_started_at = None
        await self._say_stream(_single_chunk(emergency.reply(business, last)), record=True)
        await self._wait_for_line_playback()
        targets = await self._transfer_targets()
        if targets:
            await self._alert_first(targets[0])
            await self._try_transfer(targets)
        return True

    async def _person_asked_without_transfer(self) -> None:
        """The caller wants a person and this business has no number to hand the call to."""
        reason = "Caller asked to reach a person"
        if self.call_row_id is not None:
            call_row = await self.db.get(Call, self.call_row_id)
            if call_row is not None:
                call_row.escalated = True
                call_row.escalation_reason = reason
        if not self._person_ask_told:
            await self._file_team_request(reason)
        line = (
            "That's noted - the team will call you back. Is there anything else I can help with?"
            if self._person_ask_told
            else "I can't transfer you right now, but I've noted that you want to speak to the team, "
            "and they'll call you back soon."
        )
        self._person_ask_told = True
        await self._say_stream(_single_chunk(line), record=True)

    async def on_dtmf(self, digit: str) -> None:
        """Keypad 0 means "a person". Stop whatever is being said first, then transfer."""
        menu = self.route.keypad_menu if self.mode == "customer" else None
        option = keypad_menu.option_for(menu, digit)
        if option is None and digit != "0" and not keypad_menu.is_live(menu):
            return
        self._last_activity = time.monotonic()
        await self._barge_in()
        if option is None and digit != "0":
            # A key the menu does not use: say so rather than leave the caller in silence.
            self._reply_task = asyncio.create_task(
                self._say_stream(_single_chunk("Sorry, that option isn't available."), record=False)
            )
            return
        if option is None:
            # 0 with no key of its own keeps its original meaning: reach a person.
            self._reply_task = asyncio.create_task(self.request_transfer())
            return
        logger.info("voice menu key call=%s digit=%s action=%s", self.provider_call_id, digit, option["action"])
        await self._fire_keypad_rules(digit, option)
        if option["action"] == "transfer":
            self._reply_task = asyncio.create_task(self.request_transfer(
                number=option["number"],
                reason=f"Caller pressed {digit}: {option['label']}",
                line=f"Connecting you to {option['label']}. One moment.",
            ))
        elif option["action"] == "say":
            self._reply_task = asyncio.create_task(
                self._say_stream(_single_chunk(option["message"]), record=True)
            )
        else:
            self._reply_task = asyncio.create_task(
                self._say_stream(_single_chunk("Sure, go ahead. I'm listening."), record=False)
            )

    async def _fire_keypad_rules(self, digit: str, option: dict) -> None:
        """Tell the business's automations which key was pressed. Never allowed to disturb the call."""
        try:
            if self.customer_id is None and self.caller_phone not in ("", "unknown"):
                # Pressing a key before saying anything: the caller is still a person
                # to the business, so find or create them from their number.
                resolution = await resolver.resolve(
                    self.route.business_id, IdentityKind.phone, self.caller_phone, self.db,
                )
                self.customer_id = resolution.customer.id
                await self.db.commit()
            if self.customer_id is None:
                return
            await post_call_actions.apply_rules(
                self.db, business_id=self.route.business_id, trigger_type="keypad.pressed",
                customer_id=self.customer_id, call_id=self.call_row_id, channel="voice",
                context={"digit": digit, "key_name": option["label"], "action": option["action"]},
            )
            await self.db.commit()
        except Exception:
            logger.exception("keypad automations failed call=%s", self.provider_call_id)
            try:
                await self.db.rollback()
            except Exception:
                pass

    async def _say_goodbye(self, line: str) -> bool:
        """Say a closing line, let it play out, then end the call. False if the caller spoke over it."""
        self._audio_bytes_sent = 0
        self._audio_started_at = None
        task = asyncio.create_task(self._say_stream(_single_chunk(line), record=True))
        self._reply_task = task
        await asyncio.wait({task})
        if task.cancelled():
            return False
        await self._wait_for_line_playback()
        if self.end_stream is not None:
            await self.end_stream()
        return True

    async def watch_idle(self) -> None:
        """
        End calls that have gone quiet. Without this a line left open (a phone put down,
        a voicemail, an IVR) stays connected for up to the stream timeout while the
        business pays for every minute.
        """
        while True:
            await asyncio.sleep(_WATCH_TICK)
            if self._opening_protected:
                continue
            if self._audible():
                continue
            now = time.monotonic()
            if now - self._started_at > _MAX_CALL_SECONDS:
                logger.info("voice call hit the time limit call=%s", self.provider_call_id)
                await self._say_goodbye(
                    "We have reached the time limit for this call. Please call again if you need anything else. Goodbye."
                )
                return
            quiet = now - self._last_activity
            if not self._idle_prompted and quiet > _IDLE_PROMPT_AFTER:
                self._idle_prompted = True
                self._reply_task = asyncio.create_task(
                    self._say_stream(_single_chunk("Are you still there?"), record=True)
                )
            elif self._idle_prompted and quiet > _IDLE_HANGUP_AFTER:
                logger.info("voice call silent, ending call=%s", self.provider_call_id)
                if await self._say_goodbye("I can't hear you, so I'll end the call now. Goodbye."):
                    return
                self._idle_prompted = False

    async def _transfer_targets(self) -> "list[call_routing.Target]":
        """Who this call could ring: the customer's own team member first, then whoever is free."""
        try:
            return await line_profile.plan(
                self.db, business_id=self.route.business_id, extra=self.route.extra, customer_id=self.customer_id,
                fallback=self.route.staff_phone_number,
            )
        except Exception:
            logger.exception("could not work out who to ring call=%s", self.provider_call_id)
            return call_routing.order([], self.route.staff_phone_number)

    async def request_transfer(
        self, *, number: str | None = None, reason: str | None = None, line: str | None = None,
        targets: "list[call_routing.Target] | None" = None,
    ) -> None:
        """
        The caller pressed the keypad's escape-hatch digit (0) asking for a
        person, independent of anything the AI itself decided - Plivo
        delivers DTMF over this same relay socket (RFC-2833, out of band
        from the audio codec), confirmed against Plivo's own streaming
        docs. Every enterprise IVR keeps this safety net; until now a
        caller had no way out except talking to the agent.

        Reuses _barge_in() rather than duplicating its silence-then-cancel-
        then-patch-transcript ordering - a caller pressing 0 mid-reply
        should stop hearing the AI exactly the same way a caller talking
        over it does. If nothing was playing this is close to a no-op.

        Reuses _try_transfer() (the same Live Call Modification call the
        AI's own escalate path already makes) rather than a second transfer
        mechanism - one way to bridge a call, two ways to trigger it.
        """
        await self._barge_in()

        if self.call_row_id is not None:
            call_row = await self.db.get(Call, self.call_row_id)
            if call_row is not None:
                call_row.escalated = True
                call_row.escalation_reason = reason or "Caller asked to reach a person"

        if number:  # a phone-menu key with a number of its own
            targets = [call_routing.Target(number, None, "the team")]
        elif targets is None:
            targets = await self._transfer_targets()
        if targets:
            await self._alert_first(targets[0])
            # Speak first, then wait for the line to finish playing: the
            # transfer cuts the audio stream, so anything not yet heard is lost.
            self._audio_bytes_sent = 0
            self._audio_started_at = None
            await self._say_stream(
                _single_chunk(
                    line or "Let me connect you to someone who can help with that right now."
                ),
                record=True,
            )
            await self._wait_for_line_playback()
            if await self._try_transfer(targets):
                return

        # Nobody to put them through to: the ask waits on the Talk to team page for whoever is free.
        await self._file_team_request(reason or "Caller asked to reach a person")
        await self._say_stream(
            _single_chunk(
                "There's no one else available to transfer you to right now, "
                "but I'll make sure someone follows up with you."
            ),
            record=True,
        )

    async def _wait_for_line_playback(self) -> None:
        """
        Hold the call open until the audio already sent has finished playing.

        _say_stream returns once the audio is handed over, which can be faster
        than real time. The duration comes from the bytes actually sent, not a
        guessed constant.
        """
        if self._audio_started_at is None and self._playing_until <= 0:
            return
        remaining = self._playing_until - time.monotonic()
        await asyncio.sleep(max(0.0, remaining) + _PLAYBACK_MARGIN_SECONDS)

    def _caller_summary(self) -> str | None:
        """What the caller said most recently, in their own words, for the staff member who follows up."""
        said = [t.text for t in self.turns if t.role == "caller" and t.text][-3:]
        return " | ".join(said)[:500] or None

    def _caller_asked_for_person(self) -> bool:
        """Transfer only when the caller asks for a person - not for every question the agent cannot answer."""
        last = next((t.text for t in reversed(self.turns) if t.role == "caller"), "")
        return bool(_PERSON_REQUEST.search(last or "") or _CONTACT_REQUEST.search(last or ""))

    async def _alert_first(self, target: "call_routing.Target") -> None:
        """Tell the first person we are about to ring that a call is coming, and from whom."""
        if target.user_id is None:
            return
        body = "A customer is being put through to you"
        if self.customer_id is not None:
            try:
                found = await briefing.build(
                    self.db, business_id=self.route.business_id, customer_id=self.customer_id,
                )
                if found is not None:
                    body = found.headline
            except Exception:
                logger.exception("could not build the pick-up briefing call=%s", self.provider_call_id)
        label = self.route.label
        title = f"Call coming in - {label}" if label and label != self.route.business_name else "Call coming in"
        await conflict.notify(
            self.db, business_id=self.route.business_id, user_id=target.user_id,
            title=title[:60], body=body,
            url=f"/app/inbox/{self.customer_id}" if self.customer_id else "/app/today", kind="calls",
        )

    async def _try_transfer(self, targets: "list[call_routing.Target]") -> bool:
        """
        Ask Plivo to bridge this live call to the business's configured
        staff number, via its Live Call Modification API.

        Returns False for anything short of Plivo actually accepting the
        request - the caller's job either way is the same: fall back to
        the honest "someone will follow up" message rather than claim a
        transfer that never happened. The request shape here is correct
        per Plivo's documented Transfer API; the exact timing of when
        Plivo actually cuts the Stream mid-transfer is not yet confirmed
        against a real call, since no number is connected in production
        yet - called before speaking the "connecting you" line specifically
        so a caller is only ever told a transfer is happening once Plivo
        has actually accepted the request.
        """
        connection = await self.db.get(ChannelConnection, self.route.connection_id)
        if connection is None or not connection.access_token:
            logger.warning(
                "transfer requested call=%s but no voice connection credentials found",
                self.provider_call_id,
            )
            return False

        auth_id = (connection.extra or {}).get("subaccount_auth_id")
        if not auth_id:
            logger.warning(
                "transfer requested call=%s but connection has no subaccount_auth_id",
                self.provider_call_id,
            )
            return False

        if any(t.step is not None for t in targets):
            # A number with its own "who answers" list: levels, together-rings and the no-answer choice.
            from shared.channels.voice.answer import plan_query

            query = plan_query(
                targets, connection_id=self.route.connection_id, call_id=self.call_row_id, caller=self.caller_phone,
            )
        else:
            query = {"t": call_routing.encode(targets), "i": "0"}
            if self.call_row_id is not None:
                query["call"] = str(self.call_row_id)
        aleg_url = f"{settings.public_base_url.rstrip('/')}/voice/transfer-xml?{urlencode(query)}"
        try:
            await plivo_client.transfer_call(
                auth_id=auth_id,
                auth_token=decrypt(connection.access_token),
                call_uuid=self.provider_call_id,
                aleg_url=aleg_url,
            )
        except plivo_client.PlivoError:
            logger.exception("call transfer failed call=%s", self.provider_call_id)
            return False

        logger.info(
            "call transfer triggered call=%s to=+%s",
            self.provider_call_id, [t.number for t in targets],
        )
        if self.end_stream is not None:
            await self.end_stream()
        return True

    async def _say_stream(self, text_chunks, *, record: bool) -> None:
        """
        Speak a reply as its text arrives, tracking what actually reached
        the caller and what Claude has said so far as one and the same
        growing string.

        `_spoken_chars` is read by `_barge_in` if this gets cut off
        mid-flow, which is how a partial sentence becomes the honest record
        instead of the whole thing - unchanged from before streaming, but
        now measured against `turn.text` as it grows rather than a string
        that was already complete when speaking began. `self.history[-1]`
        is kept live-updated for the same reason: `_barge_in` patches
        `self.history[-1]["content"]` on interruption, and that code was
        never rewritten - it still finds an assistant entry there because
        one is appended immediately, not after the reply is fully known.
        """
        turn = Turn(role="agent", text="", complete=False)
        self.turns.append(turn)
        if record:
            self.history.append({"role": "assistant", "content": ""})

        async def tracked_chunks():
            async for chunk in text_chunks:
                turn.text += (" " if turn.text and not turn.text.endswith(" ") else "") + chunk
                if record:
                    self.history[-1]["content"] = turn.text
                yield chunk

        self._spoken_chars = 0
        self._reply_audio_start = None
        self._reply_audio_seconds = 0.0
        t_start = time.monotonic()
        t_first_chunk: float | None = None
        try:
            async for chunk in self.speak(tracked_chunks()):
                if t_first_chunk is None:
                    t_first_chunk = time.monotonic()
                if self._audio_started_at is None:
                    self._audio_started_at = time.monotonic()
                self._audio_bytes_sent += len(chunk)
                # Plivo plays what it is given in order, at 8,000 bytes a second: this chunk starts when the one
                # before it ends (or now, if the line had gone quiet) and adds its own length.
                seconds = len(chunk) / _MULAW_BYTES_PER_SECOND
                plays_from = max(self._playing_until, time.monotonic())
                if self._reply_audio_start is None:
                    self._reply_audio_start = plays_from
                self._playing_until = plays_from + seconds
                self._reply_audio_seconds += seconds
                await self.send_audio(chunk)
                # Rough proportional tracking - good enough for barge-in
                # recovery, not claimed as exact.
                self._spoken_chars = min(
                    len(turn.text), self._spoken_chars + max(1, len(chunk) // 40)
                )
            turn.complete = True
            self._spoken_chars = len(turn.text)
        except asyncio.CancelledError:
            raise
        finally:
            if t_first_chunk is not None:
                logger.info(
                    "voice latency call=%s tts_connect_and_first_chunk=%.2fs",
                    self.provider_call_id,
                    t_first_chunk - t_start,
                )
            if turn.text.strip():
                # Paired with on_transcript's "heard" log - the other half
                # of the ground truth needed to prove whether a "repeats
                # itself" report is the agent regenerating the same reply
                # for different input, or audio/relay replaying old output.
                logger.info(
                    "voice turn call=%s said (complete=%s): %s",
                    self.provider_call_id, turn.complete, said(turn.text),
                )
            # Quiet is counted from when the caller stops hearing the agent, not from when the audio was sent.
            self._last_activity = max(time.monotonic(), self._playing_until)
            if record and turn.text.strip() and self.mode != "owner":
                await self._store_turn(
                    direction=Direction.outbound,
                    text=turn.text[: self._spoken_chars] if not turn.complete else turn.text,
                )

    async def _store_turn(self, *, direction: Direction, text: str) -> None:
        """
        Write this turn through the same path every channel uses.

        This one line is what makes a phone call join the same customer
        record as a WhatsApp conversation - identity resolves on phone
        number, and voice needs no special case anywhere downstream.
        """
        if not text.strip():
            return
        try:
            result = await ingest.ingest(
                business_id=self.route.business_id,
                channel=Channel.voice,
                direction=direction,
                identity_kind=IdentityKind.phone,
                identity_value=self.caller_phone,
                external_id=f"{self.provider_call_id}:{int(time.time() * 1000)}",
                text=text,
                occurred_at=datetime.now(timezone.utc),
                # A call transcript is drafted-and-approved territory later,
                # not something to draft a reply to - the reply already
                # happened, out loud.
                enqueue_analysis=True,
                db=self.db,
            )
            if result.customer is not None:
                self.customer_id = result.customer.id
            if direction == Direction.inbound and result.message is not None:
                self._last_inbound_message_id = result.message.id
            await self.db.commit()
        except Exception:
            logger.exception("failed to store call turn - continuing the call")
            await self.db.rollback()
