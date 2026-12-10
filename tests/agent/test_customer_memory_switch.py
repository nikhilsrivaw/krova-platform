"""CUSTOMER_MEMORY_AI off: no conversation is read for promises/signals/quotations and no profile is compressed."""

import asyncio
import os
import uuid
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

from services.workers import analyse  # noqa: E402
from shared.billing import guards  # noqa: E402
from shared.config.settings import settings  # noqa: E402
from shared.db.models import Business, Customer, Direction, Message  # noqa: E402


class _Db:
    def __init__(self, rows):
        self.rows = rows

    async def get(self, model, _id):
        return self.rows.get(model)


def test_memory_off_reads_nothing_and_marks_the_message_read(monkeypatch):
    message = SimpleNamespace(id=uuid.uuid4(), customer_id=uuid.uuid4(), business_id=uuid.uuid4(), analysed_at=None,
                              direction=Direction.inbound)
    db = _Db({Message: message, Customer: SimpleNamespace(is_private=False), Business: SimpleNamespace(vertical="x")})

    async def not_blocked(*_):
        return False

    async def must_not_run(*_a, **_k):
        raise AssertionError("the conversation was read")

    monkeypatch.setattr(guards, "plan_blocked", not_blocked)
    monkeypatch.setattr(analyse, "_superseded", must_not_run)
    monkeypatch.setattr(analyse, "_window", must_not_run)
    monkeypatch.setattr(analyse.verticals, "conversation_options", lambda v: {})
    monkeypatch.setattr(settings, "customer_memory_ai", False)
    assert asyncio.run(analyse.analyse_message(message.id, db)) == 0
    assert message.analysed_at is not None


def test_memory_off_compresses_no_profile(monkeypatch):
    from services.api import scheduler
    from shared.db import session

    opened = []
    monkeypatch.setattr(session, "AsyncSessionLocal", lambda: opened.append(1))
    monkeypatch.setattr(settings, "customer_memory_ai", False)
    asyncio.run(scheduler.compress_profiles())
    assert opened == []  # returned before opening the database at all
