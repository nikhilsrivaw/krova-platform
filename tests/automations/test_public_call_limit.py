"""A call rule on a public trigger (a lead form anyone can fill) cannot ring the same number twice a day, or run away."""

import asyncio
import os
import uuid

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("JWT_SECRET", "test-secret")

import pytest  # noqa: E402

from shared.care import post_call_actions as pca  # noqa: E402


class _Counts:
    """A db whose two count queries return the given numbers, in order."""

    def __init__(self, *counts):
        self.counts = list(counts)
        self.queries = []

    async def execute(self, query):
        self.queries.append(str(query))
        value = self.counts.pop(0)

        class _R:
            def scalar_one(self_inner):
                return value

        return _R()


def _check(db):
    return asyncio.run(pca._check_public_call(db, uuid.uuid4(), uuid.uuid4()))


def test_a_new_number_under_the_hourly_limit_is_called():
    _check(_Counts(0, 3))


def test_the_same_number_twice_in_a_day_is_not_called_again():
    with pytest.raises(pca.NoRecipient, match="last 24 hours"):
        _check(_Counts(1, 0))


def test_too_many_form_calls_in_an_hour_pause():
    with pytest.raises(pca.NoRecipient, match="paused to stop misuse"):
        _check(_Counts(0, pca.LEAD_CALLS_PER_HOUR))


def test_only_public_triggers_are_limited():
    assert "lead.received" in pca.PUBLIC_TRIGGERS
    assert "call.missed" not in pca.PUBLIC_TRIGGERS


def test_place_call_on_a_lead_checks_the_limits_first(monkeypatch):
    calls = []

    async def _blocked(*args):
        raise pca.NoRecipient("limit")

    async def _place(*args):
        calls.append("placed")
        return True

    monkeypatch.setattr(pca, "_check_public_call", _blocked)
    monkeypatch.setattr(pca, "_place_call", _place)

    async def _plan_ok(*args):
        return False

    import shared.billing.guards as guards

    monkeypatch.setattr(guards, "plan_blocked", _plan_ok)
    with pytest.raises(pca.NoRecipient):
        asyncio.run(pca._run_step_action(
            None, business=None, customer=None, business_id=uuid.uuid4(), customer_id=uuid.uuid4(), call_id=None,
            channel=None, trigger_type="lead.received", context={}, action_type="place_call", action_config={},
            log_ref="t",
        ))
    assert calls == []
    # the same rule on a trigger nobody outside can set off is not held back
    assert asyncio.run(pca._run_step_action(
        None, business=None, customer=None, business_id=uuid.uuid4(), customer_id=uuid.uuid4(), call_id=None,
        channel=None, trigger_type="call.missed", context={}, action_type="place_call", action_config={},
        log_ref="t",
    )) is True
