"""Tests for backend-rails: mock x402 adapter + EnforcementPoint.

These use contract-honoring fakes for the PDP and AuditSink (owned by
backend-core / backend-audit) so the rails layer can be verified in isolation.
The fakes mimic exactly the behaviour INTERFACES.md specifies:
  * decide() returns a Decision; on ALLOW it carries a reservation_id and the
    fake ledger holds budget; commit/release resolve that hold.
  * AuditSink.append(intent, decision, outcome) records once per call.
Once backend-core/backend-audit land, the integration tests (test-engineer)
exercise the real objects through the same EnforcementPoint.
"""
from __future__ import annotations

import pytest

from curb.enforcement import EnforcementPoint
from curb.models import (
    Decision,
    Money,
    PaymentIntent,
    Verdict,
)
from curb.rails import MockFacilitator, build_intent_from_challenge
from curb.rails.x402 import _resolve_currency


# --------------------------------------------------------------------------
# Contract-honoring fakes for the not-yet-built PDP / AuditSink
# --------------------------------------------------------------------------


class FakePDP:
    """Minimal PDP honoring the decide/commit/release contract.

    `verdict_for` lets a test force ALLOW/DENY. Tracks commit/release calls so
    we can assert the reservation is resolved exactly once on each path.
    """

    def __init__(self, verdict: Verdict = Verdict.ALLOW, reason: str = "ok"):
        self.verdict = verdict
        self.reason = reason
        self.committed: list[tuple[str, str]] = []
        self.released: list[str] = []
        self._rsv_counter = 0

    def decide(self, intent: PaymentIntent) -> Decision:
        if self.verdict == Verdict.ALLOW:
            self._rsv_counter += 1
            rsv_id = f"rsv_fake_{self._rsv_counter}"
            return Decision(
                intent_id=intent.intent_id,
                verdict=Verdict.ALLOW,
                reason=self.reason,
                reservation_id=rsv_id,
            )
        return Decision(
            intent_id=intent.intent_id,
            verdict=self.verdict,
            reason=self.reason,
            reservation_id=None,
        )

    def commit(self, reservation_id: str, settlement_ref: str) -> None:
        self.committed.append((reservation_id, settlement_ref))

    def release(self, reservation_id: str) -> None:
        self.released.append(reservation_id)


class FakeAudit:
    """Records every append so we can assert exactly-one-per-pay()."""

    def __init__(self):
        self.entries: list[tuple] = []

    def append(self, intent, decision, outcome):
        self.entries.append((intent, decision, outcome))
        return object()


def make_intent(amount="5.00", currency="USDC", counterparty="merchant_abc") -> PaymentIntent:
    return PaymentIntent(
        agent_id="agent_1",
        principal_id="user_1",
        mandate_id="mnd_1",
        amount=Money.parse(amount, currency),
        counterparty_id=counterparty,
    )


# --------------------------------------------------------------------------
# build_intent_from_challenge
# --------------------------------------------------------------------------


def test_build_intent_basic():
    raw = {
        "rail": "x402",
        "amount": "5.00",
        "asset": "USDC",
        "pay_to": "merchant_abc",
        "pay_to_display": "Acme Search",
        "resource": "https://api.acme.test/search",
    }
    intent = build_intent_from_challenge(raw, mandate_id="mnd_1", agent_id="a1", principal_id="p1")
    assert intent.rail == "x402"
    assert intent.amount.currency == "USDC"
    assert intent.amount.minor == 5_000_000  # 5.00 USDC at 6dp
    assert intent.counterparty_id == "merchant_abc"
    assert intent.counterparty_display == "Acme Search"
    assert intent.resource == "https://api.acme.test/search"
    assert intent.mandate_id == "mnd_1"
    assert intent.agent_id == "a1"
    assert intent.principal_id == "p1"


def test_build_intent_accepts_envelope():
    raw = {
        "accepts": [
            {"amount": "1.50", "asset": "EUR", "pay_to": "shop_1", "resource": "r"}
        ]
    }
    intent = build_intent_from_challenge(raw, "mnd_2", "a2", "p2", mandate_version=3, run_id="run_9")
    assert intent.amount.minor == 150  # 1.50 EUR at 2dp
    assert intent.counterparty_id == "shop_1"
    assert intent.mandate_version == 3
    assert intent.run_id == "run_9"


def test_build_intent_camelcase_payto():
    raw = {"amount": "2", "currency": "USD", "payTo": "cp_x"}
    intent = build_intent_from_challenge(raw, "m", "a", "p")
    assert intent.counterparty_id == "cp_x"
    assert intent.amount.minor == 200


@pytest.mark.parametrize(
    "raw",
    [
        {"asset": "USDC", "pay_to": "x"},  # missing amount
        {"amount": "1", "pay_to": "x"},  # missing asset
        {"amount": "1", "asset": "USDC"},  # missing counterparty
        {"accepts": []},  # empty accepts
        {"accepts": "nope"},  # malformed accepts
    ],
)
def test_build_intent_malformed_raises(raw):
    with pytest.raises(ValueError):
        build_intent_from_challenge(raw, "m", "a", "p")


def test_build_intent_rejects_non_dict():
    with pytest.raises(ValueError):
        build_intent_from_challenge("not-a-dict", "m", "a", "p")  # type: ignore[arg-type]


def test_resolve_currency_passthrough():
    assert _resolve_currency("usdc") == "USDC"
    assert _resolve_currency("KUDOS") == "KUDOS"  # unknown alias -> uppercased as-is


# --------------------------------------------------------------------------
# MockFacilitator
# --------------------------------------------------------------------------


def test_facilitator_success_deterministic():
    fac = MockFacilitator()
    intent = make_intent()
    ok1, ref1 = fac.settle(intent)
    ok2, ref2 = fac.settle(intent)  # same intent -> same ref
    assert ok1 and ok2
    assert ref1 and ref1.startswith("x402_")
    assert ref1 == ref2
    assert fac.call_count == 2


def test_facilitator_distinct_intents_distinct_refs():
    fac = MockFacilitator()
    r_a = fac.settle(make_intent())[1]
    r_b = fac.settle(make_intent())[1]
    assert r_a != r_b  # different intent_id/nonce


def test_facilitator_global_fail():
    fac = MockFacilitator(fail=True)
    ok, ref = fac.settle(make_intent())
    assert ok is False and ref is None


def test_facilitator_per_counterparty_fail():
    fac = MockFacilitator(fail_counterparties=["bad_cp"])
    assert fac.settle(make_intent(counterparty="good_cp"))[0] is True
    assert fac.settle(make_intent(counterparty="bad_cp"))[0] is False


def test_facilitator_runtime_failure_toggle():
    fac = MockFacilitator()
    intent = make_intent(counterparty="cp1")
    assert fac.settle(intent)[0] is True
    fac.force_failure("cp1")
    assert fac.settle(intent)[0] is False
    fac.clear_failure("cp1")
    assert fac.settle(intent)[0] is True


# --------------------------------------------------------------------------
# EnforcementPoint
# --------------------------------------------------------------------------


def test_pay_allow_commits_and_audits_once():
    pdp, audit, fac = FakePDP(Verdict.ALLOW), FakeAudit(), MockFacilitator()
    ep = EnforcementPoint(pdp, fac, audit)
    intent = make_intent()

    result = ep.pay(intent)

    assert result["verdict"] == "ALLOW"
    assert result["settlement_ref"] and result["settlement_ref"].startswith("x402_")
    assert result["reason"] == "ok"
    # committed exactly the reservation, never released
    assert len(pdp.committed) == 1
    assert pdp.committed[0][1] == result["settlement_ref"]
    assert pdp.released == []
    # exactly one audit entry, with a settled outcome carrying the ref
    assert len(audit.entries) == 1
    _, decision, outcome = audit.entries[0]
    assert decision.verdict == Verdict.ALLOW
    assert outcome.state == "settled"
    assert outcome.settlement_ref == result["settlement_ref"]


def test_pay_deny_settles_nothing_audits_once():
    pdp, audit, fac = FakePDP(Verdict.DENY, reason="over_budget"), FakeAudit(), MockFacilitator()
    ep = EnforcementPoint(pdp, fac, audit)

    result = ep.pay(make_intent())

    assert result["verdict"] == "DENY"
    assert result["settlement_ref"] is None
    assert result["reason"] == "over_budget"
    assert fac.call_count == 0  # facilitator never touched on DENY
    assert pdp.committed == [] and pdp.released == []
    assert len(audit.entries) == 1
    assert audit.entries[0][2].state == "refused"


def test_pay_allow_then_settlement_fails_releases_and_audits_once():
    pdp = FakePDP(Verdict.ALLOW)
    audit = FakeAudit()
    fac = MockFacilitator(fail=True)  # rail fails
    ep = EnforcementPoint(pdp, fac, audit)

    result = ep.pay(make_intent())

    assert result["verdict"] == "ALLOW"
    assert result["settlement_ref"] is None
    # held budget was released, never committed
    assert pdp.committed == []
    assert len(pdp.released) == 1
    # still exactly one audit entry, marked failed
    assert len(audit.entries) == 1
    assert audit.entries[0][2].state == "failed"


def test_pay_step_up_settles_nothing():
    pdp, audit, fac = FakePDP(Verdict.STEP_UP, reason="needs_approval"), FakeAudit(), MockFacilitator()
    ep = EnforcementPoint(pdp, fac, audit)

    result = ep.pay(make_intent())

    assert result["verdict"] == "STEP_UP"
    assert result["settlement_ref"] is None
    assert fac.call_count == 0
    assert len(audit.entries) == 1
    assert audit.entries[0][2].state == "step_up_pending"


def test_retry_storm_releases_each_attempt():
    """Forced failures across many attempts: every reservation is released,
    nothing commits, the rail is hammered. (Circuit-opening itself is the
    PDP's job; here we prove the rails layer never leaks a held budget.)"""
    pdp = FakePDP(Verdict.ALLOW)
    audit = FakeAudit()
    fac = MockFacilitator(fail_counterparties=["flaky_cp"])
    ep = EnforcementPoint(pdp, fac, audit)

    attempts = 5
    for _ in range(attempts):
        ep.pay(make_intent(counterparty="flaky_cp"))

    assert pdp.committed == []
    assert len(pdp.released) == attempts
    assert fac.call_count == attempts
    assert len(audit.entries) == attempts
    assert all(e[2].state == "failed" for e in audit.entries)
