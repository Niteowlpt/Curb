"""Curb rails — rail adapters that translate a payment rail's wire protocol
into the rail-neutral `PaymentIntent` the PDP reasons about, plus the mock
settlement facilitators used to exercise the two-phase firewall offline.

Ships two rails: mock **x402** and mock **Open Payments** (Interledger). Both
are offline — no testnet, no real funds.
"""
from curb.rails.open_payments import (
    OpenPaymentsSettler,
    build_intent_from_quote,
)
from curb.rails.x402 import MockFacilitator, build_intent_from_challenge

__all__ = [
    "MockFacilitator",
    "build_intent_from_challenge",
    "OpenPaymentsSettler",
    "build_intent_from_quote",
]
