"""Contract-level smoke tests against the FROZEN curb.models.

These never touch sibling modules, so they pass from minute one and act as a
canary: if these break, the model contract or the test harness changed.
"""
from __future__ import annotations

from curb.models import (
    CURRENCY_EXPONENT,
    Decision,
    Money,
    Outcome,
    PaymentIntent,
    Verdict,
)


def test_money_parse_eur_minor_units():
    assert Money.parse("5.00", "EUR").minor == 500
    assert Money.parse("0.01", "EUR").minor == 1
    assert Money.parse("100", "EUR").minor == 10_000


def test_money_parse_usdc_six_dp():
    # USDC is 6-dp micro-units per CURRENCY_EXPONENT.
    assert CURRENCY_EXPONENT["USDC"] == 6
    assert Money.parse("1.5", "USDC").minor == 1_500_000


def test_money_str_roundtrip():
    m = Money.parse("12.34", "EUR")
    assert str(m) == "12.34 EUR"
    assert m.major_str() == "12.34"


def test_builders_wire_mandate_into_intent(mk_mandate, mk_intent, eur_money):
    mandate = mk_mandate(version=3)
    intent = mk_intent(mandate, amount=eur_money("7.50"), counterparty_id="cp_x")
    assert isinstance(intent, PaymentIntent)
    assert intent.mandate_id == mandate.mandate_id
    assert intent.mandate_version == 3
    assert intent.principal_id == mandate.principal_id
    assert intent.agent_id == mandate.subject_agent_id
    assert intent.amount.minor == 750
    assert intent.counterparty_id == "cp_x"
    # nonce + intent_id are auto-generated and unique per intent (replay guard)
    other = mk_intent(mandate)
    assert intent.intent_id != other.intent_id
    assert intent.nonce != other.nonce


def test_decision_and_outcome_shapes():
    d = Decision(intent_id="int_1", verdict=Verdict.ALLOW, reason="ok")
    assert d.verdict is Verdict.ALLOW
    assert d.reservation_id is None
    o = Outcome(state="settled", settlement_ref="x402_tx_1")
    assert o.state == "settled"
    assert o.settlement_ref == "x402_tx_1"
