"""PICK_KNOWN_BRIEF: the knowledge pick reads the always-read cards by heading only (context.known_topics)."""

import os
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from shared.ai import context as ctx  # noqa: E402
from shared.ai import knowledge_pick as kp  # noqa: E402
from shared.config.settings import settings  # noqa: E402

CARDS = [
    {"topic": "where", "title": "Campus and study centres", "content": "Main campus at Shantipuram, Prayagraj. " * 20},
    {"card": "bank", "title": "What is the ABC-ID?", "content": "Academic Bank of Credits ID"},
    {"topic": "catalogue", "title": "Catalogue", "content": "..."},
    {"card": "faq", "title": "How to apply for admission?", "content": "Online at the admission site."},
]


def _context(**over):
    base = dict(dna_summary="A state open university.", line_note=None, pricing_notes=None, offerings="BA, BCA, MBA",
                opening_hours=None, availability=None, open_shifts=None, knowledge=CARDS)
    c = SimpleNamespace(**{**base, **over})
    c.known_topics = lambda: ctx.AgentContext.known_topics(c)
    c.known_facts = lambda: "FULL FACTS " + CARDS[0]["content"]
    return c


def test_headings_only_not_the_card_text():
    topics = _context().known_topics()
    assert "- Campus and study centres" in topics and "- How to apply for admission?" in topics
    assert "- About the business" in topics and "- What they offer" in topics
    assert "Shantipuram" not in topics and "Opening hours" not in topics


def test_bank_and_catalogue_stay_off_the_headings():
    topics = _context().known_topics()
    assert "ABC-ID" not in topics and "Catalogue" not in topics


def test_the_switch_decides_what_the_pick_reads(monkeypatch):
    c = _context()
    monkeypatch.setattr(settings, "pick_known_brief", False)
    assert kp._known(c).startswith("FULL FACTS")
    monkeypatch.setattr(settings, "pick_known_brief", True)
    brief = kp._known(c)
    assert brief.startswith(kp.KNOWN_BRIEF) and "Shantipuram" not in brief and len(brief) < len(c.known_facts()) / 2


def test_nothing_written_means_nothing_known(monkeypatch):
    monkeypatch.setattr(settings, "pick_known_brief", True)
    assert kp._known(_context(dna_summary=None, offerings=None, knowledge=[])) == ""
