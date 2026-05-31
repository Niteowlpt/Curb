"""Integration: the Open Payments (Interledger) rail driving the REAL core PDP.

Mirrors test_rails_integration.py (which exercises the x402 rail): we wire the
genuine PolicyDecisionPoint + Ledger + MandateStore so we prove the Open
Payments adapter integrates with core through the same EnforcementPoint. A tiny
recording-fake AuditSink keeps assertions on the rails behaviour.

Coverage:
  * within-budget ALLOW via OpenPaymentsSettler() (no client)
  * over per-tx and over cumulative -> DENY (nothing settled)
  * rail-not-in-scope -> DENY (settler untouched)
  * retry-storm -> exact failed/refused sequence + breaker opens
  * injected-client delegation -> ref is the client's outgoing-payment id
  * CROSS-RAIL: one engine, one mandate, x402 + open_payments share a budget
  * build_intent_from_quote unit tests (minor-unit + exactness guards)
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from curb.enforcement import EnforcementPoint
from curb.ledger import BREAKER_MAX_FAILURES, Ledger
from curb.models import (
    BudgetCap,
    CounterpartyRule,
    Mandate,
    Money,
    PaymentIntent,
    Scope,
    Window,
    utcnow,
)
from curb.pdp import PolicyDecisionPoint
from curb.rails import (
    MockFacilitator,
    OpenPaymentsSettler,
    build_intent_from_challenge,
    build_intent_from_quote,
)
from curb.store import MandateStore


class RecordingAudit:
    def __init__(self):
        self.entries = []

    def append(self, intent, decision, outcome):
        self.entries.append((intent, decision, outcome))
        return object()


class FakeOpClient:
    """Stand-in Interledger open-payments client for the delegation test.

    Records each call and returns an object whose `.id` is the outgoing-payment
    resource URL the real client would return.
    """

    def __init__(self, outgoing_payment_id="https://sender-ase.example/outgoing-payments/op_123"):
        self.outgoing_payment_id = outgoing_payment_id
        self.call_count = 0

    def create_outgoing_payment(self, intent):
        self.call_count += 1

        class _Resource:
            id = self.outgoing_payment_id

        return _Resource()


def _mandate(
    *,
    per_tx="10.00",
    total="20.00",
    currency="USDC",
    rails=None,
    agent="agent_1",
    principal="user_1",
):
    scope = Scope(
        rails=list(rails) if rails is not None else ["open_payments"],
        per_tx_max=Money.parse(per_tx, currency),
        budgets=[BudgetCap(window=Window.TOTAL, cap=Money.parse(total, currency))],
        counterparties=CounterpartyRule(mode="allow", patterns=["*"]),
    )
    return Mandate(
        principal_id=principal,
        subject_agent_id=agent,
        expires_at=utcnow() + timedelta(days=1),
        scope=scope,
    )


def _op_quote(
    *,
    value="2600",
    asset_code="USD",
    asset_scale=2,
    receiver="https://payee-ase.example/incoming-payments/xyz",
):
    """A mock Open Payments quote, as a sender resource server would emit."""
    return {
        "id": "https://sender-ase.example/quotes/abc",
        "walletAddress": "https://sender-ase.example/alice",
        "receiver": receiver,
        "debitAmount": {"value": value, "assetCode": asset_code, "assetScale": asset_scale},
        "receiveAmount": {"value": value, "assetCode": asset_code, "assetScale": asset_scale},
    }


def _op_intent(
    mandate,
    *,
    value="2600",
    asset_code="USD",
    asset_scale=2,
    receiver="https://payee-ase.example/incoming-payments/xyz",
):
    quote = _op_quote(value=value, asset_code=asset_code, asset_scale=asset_scale, receiver=receiver)
    return build_intent_from_quote(
        quote,
        mandate_id=mandate.mandate_id,
        agent_id=mandate.subject_agent_id,
        principal_id=mandate.principal_id,
        mandate_version=mandate.version,
    )


def _stack(settler):
    ledger = Ledger()
    store = MandateStore()
    pdp = PolicyDecisionPoint(ledger, store, RecordingAudit())
    audit = RecordingAudit()
    ep = EnforcementPoint(pdp, settler, audit)
    return ep, pdp, ledger, store, audit


# --- (a) within-budget ALLOW -------------------------------------------------

def test_op_within_budget_allows_and_commits():
    """Within budget -> ALLOW, op_ ref, 1 settled audit entry, budget consumed."""
    ep, pdp, ledger, store, audit = _stack(OpenPaymentsSettler())
    m = _mandate(per_tx="50.00", total="100.00", currency="USD", rails=["open_payments"])
    store.put(m)

    # debitAmount value 2600 minor (USD scale 2) == 26.00 USD
    result = ep.pay(_op_intent(m, value="2600", asset_code="USD", asset_scale=2))

    assert result["verdict"] == "ALLOW"
    assert result["settlement_ref"].startswith("op_")
    assert len(audit.entries) == 1
    assert audit.entries[0][2].state == "settled"
    assert ledger.consumed(m.mandate_id, "USD", Window.TOTAL) == 2600


# --- (b) over per-tx and over cumulative -> DENY -----------------------------

def test_op_over_per_tx_denies_nothing_settled():
    """Per-tx cap exceeded -> DENY, settler untouched."""
    settler = OpenPaymentsSettler()
    ep, pdp, ledger, store, audit = _stack(settler)
    m = _mandate(per_tx="10.00", total="100.00", currency="USD", rails=["open_payments"])
    store.put(m)

    # 5000 minor == 50.00 USD > 10.00 per-tx
    result = ep.pay(_op_intent(m, value="5000", asset_code="USD", asset_scale=2))

    assert result["verdict"] == "DENY"
    assert result["settlement_ref"] is None
    assert settler.call_count == 0
    assert audit.entries[0][2].state == "refused"


def test_op_over_cumulative_denies_third_tx():
    """Cumulative TOTAL cap -> third spend over the cap DENIES; nothing leaks."""
    settler = OpenPaymentsSettler()
    ep, pdp, ledger, store, audit = _stack(settler)
    m = _mandate(per_tx="10.00", total="20.00", currency="USD", rails=["open_payments"])
    store.put(m)

    r1 = ep.pay(_op_intent(m, value="800"))   # 8.00 committed
    r2 = ep.pay(_op_intent(m, value="800"))   # 16.00 committed
    r3 = ep.pay(_op_intent(m, value="800"))   # 24.00 > 20.00 -> DENY

    assert (r1["verdict"], r2["verdict"], r3["verdict"]) == ("ALLOW", "ALLOW", "DENY")
    assert ledger.consumed(m.mandate_id, "USD", Window.TOTAL) == 1600
    assert r3["settlement_ref"] is None
    # exactly two of the three reached the settler (the denied one never did)
    assert settler.call_count == 2


# --- (c) rail not in scope -> DENY -------------------------------------------

def test_op_rail_not_in_scope_denied():
    """Mandate permits only x402; an open_payments intent is DENIED at the PDP,
    settler untouched."""
    settler = OpenPaymentsSettler()
    ep, pdp, ledger, store, audit = _stack(settler)
    m = _mandate(per_tx="50.00", total="100.00", currency="USD", rails=["x402"])
    store.put(m)

    result = ep.pay(_op_intent(m, value="2600"))

    assert result["verdict"] == "DENY"
    assert "rail_not_in_scope" in result["reason"]
    assert settler.call_count == 0
    assert result["settlement_ref"] is None


# --- (d) retry storm -> exact sequence + breaker -----------------------------

def test_op_retry_storm_exact_outcome_sequence():
    """Six forced-failure pays: failed x3 then refused x3 once the circuit opens.

    The breaker is fed EXACTLY ONCE per failure by core (pdp.release); the
    settler does NOT feed it. If it did, the circuit would open after
    BREAKER_MAX_FAILURES/2 and the sequence would differ.
    """
    assert BREAKER_MAX_FAILURES == 3, "this exact-sequence test assumes the default 3"
    cp = "https://payee-ase.example/incoming-payments/flaky"
    settler = OpenPaymentsSettler(fail_counterparties=[cp])
    ep, pdp, ledger, store, audit = _stack(settler)
    m = _mandate(per_tx="10.00", total="1000.00", currency="USD", rails=["open_payments"])
    store.put(m)

    for _ in range(6):
        ep.pay(_op_intent(m, value="500", receiver=cp))

    sequence = [e[2].state for e in audit.entries]
    assert sequence == ["failed", "failed", "failed", "refused", "refused", "refused"]
    assert settler.call_count == 3
    assert ledger.consumed(m.mandate_id, "USD", Window.TOTAL) == 0


# --- (e) injected-client delegation ------------------------------------------

def test_op_injected_client_delegates_and_uses_returned_id():
    """With a client injected, settle delegates to create_outgoing_payment and
    the settlement_ref is the client's outgoing-payment id (NOT an op_ ref)."""
    fake = FakeOpClient(outgoing_payment_id="https://sender-ase.example/outgoing-payments/op_xyz")
    settler = OpenPaymentsSettler(client=fake)
    ep, pdp, ledger, store, audit = _stack(settler)
    m = _mandate(per_tx="50.00", total="100.00", currency="USD", rails=["open_payments"])
    store.put(m)

    result = ep.pay(_op_intent(m, value="2600"))

    assert result["verdict"] == "ALLOW"
    assert result["settlement_ref"] == "https://sender-ase.example/outgoing-payments/op_xyz"
    assert not result["settlement_ref"].startswith("op_")
    assert fake.call_count == 1


# --- (f) cross-rail through one engine ---------------------------------------

def test_cross_rail_x402_and_open_payments_share_one_budget():
    """ONE ledger/store/pdp/audit; a mandate that permits BOTH rails. An x402
    spend and an open_payments spend both ALLOW and draw on the SAME budget; a
    third rail not in scope is DENIED."""
    ledger = Ledger()
    store = MandateStore()
    pdp = PolicyDecisionPoint(ledger, store, RecordingAudit())
    audit = RecordingAudit()

    m = _mandate(per_tx="50.00", total="100.00", currency="USD",
                 rails=["x402", "open_payments"])
    store.put(m)

    ep_x402 = EnforcementPoint(pdp, MockFacilitator(), audit)
    ep_op = EnforcementPoint(pdp, OpenPaymentsSettler(), audit)

    # x402 challenge: 20.00 USD major-unit decimal string
    x402_intent = build_intent_from_challenge(
        {"rail": "x402", "amount": "20.00", "asset": "USD", "pay_to": "merchant_abc"},
        mandate_id=m.mandate_id,
        agent_id=m.subject_agent_id,
        principal_id=m.principal_id,
        mandate_version=m.version,
    )
    r_x402 = ep_x402.pay(x402_intent)

    # open_payments quote: 2600 minor == 26.00 USD
    r_op = ep_op.pay(_op_intent(m, value="2600"))

    assert r_x402["verdict"] == "ALLOW"
    assert r_x402["settlement_ref"].startswith("x402_")
    assert r_op["verdict"] == "ALLOW"
    assert r_op["settlement_ref"].startswith("op_")

    # Both spends drew on the one shared budget: 2000 + 2600 == 4600 minor.
    assert ledger.consumed(m.mandate_id, "USD", Window.TOTAL) == 4600

    # A third rail not in scope is DENIED.
    taler_intent = PaymentIntent(
        agent_id=m.subject_agent_id,
        principal_id=m.principal_id,
        mandate_id=m.mandate_id,
        mandate_version=m.version,
        rail="taler",
        amount=Money(currency="USD", minor=100),
        counterparty_id="merchant_abc",
    )
    r_taler = ep_op.pay(taler_intent)
    assert r_taler["verdict"] == "DENY"
    assert "rail_not_in_scope" in r_taler["reason"]


# --- (g) build_intent_from_quote unit tests ----------------------------------

def test_build_intent_from_quote_usd_minor_units():
    """USD assetScale 2, value 2600 -> minor 2600, currency USD."""
    intent = build_intent_from_quote(
        _op_quote(value="2600", asset_code="USD", asset_scale=2),
        mandate_id="mnd_x", agent_id="agent_1", principal_id="user_1",
    )
    assert intent.amount.minor == 2600
    assert intent.amount.currency == "USD"
    assert intent.rail == "open_payments"
    assert intent.counterparty_id == "https://payee-ase.example/incoming-payments/xyz"
    assert intent.resource == "https://payee-ase.example/incoming-payments/xyz"


def test_build_intent_from_quote_usdc_scale_6():
    """USDC assetScale 6, value 1500000 -> minor 1500000 (== 1.50 USDC)."""
    intent = build_intent_from_quote(
        _op_quote(value="1500000", asset_code="USDC", asset_scale=6),
        mandate_id="mnd_x", agent_id="agent_1", principal_id="user_1",
    )
    assert intent.amount.minor == 1500000
    assert intent.amount.currency == "USDC"


def test_build_intent_from_quote_lowercase_asset_code_normalized():
    """assetCode is upper-cased so it matches CURRENCY_EXPONENT keys."""
    intent = build_intent_from_quote(
        _op_quote(value="2600", asset_code="usd", asset_scale=2),
        mandate_id="mnd_x", agent_id="agent_1", principal_id="user_1",
    )
    assert intent.amount.currency == "USD"
    assert intent.amount.minor == 2600


def test_build_intent_from_quote_scale_mismatch_raises():
    """assetScale 6 for USD (expected 2) -> ValueError (won't misread minor)."""
    with pytest.raises(ValueError):
        build_intent_from_quote(
            _op_quote(value="2600", asset_code="USD", asset_scale=6),
            mandate_id="mnd_x", agent_id="agent_1", principal_id="user_1",
        )


def test_build_intent_from_quote_unknown_currency_raises():
    with pytest.raises(ValueError):
        build_intent_from_quote(
            _op_quote(value="2600", asset_code="XYZ", asset_scale=2),
            mandate_id="mnd_x", agent_id="agent_1", principal_id="user_1",
        )


def test_build_intent_from_quote_missing_debit_amount_raises():
    quote = _op_quote()
    del quote["debitAmount"]
    with pytest.raises(ValueError):
        build_intent_from_quote(
            quote, mandate_id="mnd_x", agent_id="agent_1", principal_id="user_1",
        )


def test_build_intent_from_quote_missing_receiver_raises():
    quote = _op_quote()
    del quote["receiver"]
    with pytest.raises(ValueError):
        build_intent_from_quote(
            quote, mandate_id="mnd_x", agent_id="agent_1", principal_id="user_1",
        )


def test_build_intent_from_quote_not_a_dict_raises():
    with pytest.raises(ValueError):
        build_intent_from_quote(
            "not-a-dict", mandate_id="mnd_x", agent_id="agent_1", principal_id="user_1",
        )
