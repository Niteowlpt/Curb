"""Curb rails — rail adapters that translate a payment rail's wire protocol
into the rail-neutral `PaymentIntent` the PDP reasons about, plus the mock
settlement facilitators used to exercise the two-phase firewall offline.

MVP ships a single rail: mock **x402**. No testnet, no real funds.
"""
from curb.rails.x402 import MockFacilitator, build_intent_from_challenge

__all__ = ["MockFacilitator", "build_intent_from_challenge"]
