"""Mock x402 rail adapter.

Two jobs:

  1. `build_intent_from_challenge` — turn a (mock) HTTP 402 "Payment Required"
     challenge into the rail-neutral `PaymentIntent` the PDP reasons about.
  2. `MockFacilitator.settle` — a deterministic stand-in for an x402 facilitator
     (the service that actually moves funds). It moves NO money; it returns a
     synthetic settlement reference on success, or a failure so we can exercise
     `release`-on-failure and the retry-storm circuit breaker.

PROD: swap `MockFacilitator` for a real x402 facilitator client (Coinbase
x402 / an EIP-3009 `transferWithAuthorization` settler). Curb NEVER custodies
funds — it only authorises and records; the rail moves the money and hands back
a settlement_ref (the on-chain tx hash).
"""
from __future__ import annotations

import hashlib
from typing import Iterable, Optional

from curb.models import Money, PaymentIntent

# x402 ships the amount as a major-unit decimal string + an asset symbol; we
# fold a few aliases into the currency codes Curb's Money understands.
_ASSET_ALIASES = {
    "USDC": "USDC",
    "USD": "USD",
    "EUR": "EUR",
}


def _resolve_currency(asset: str) -> str:
    a = (asset or "").upper()
    return _ASSET_ALIASES.get(a, a)


def build_intent_from_challenge(
    raw_402: dict,
    mandate_id: str,
    agent_id: str,
    principal_id: str,
    *,
    mandate_version: int = 1,
    run_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> PaymentIntent:
    """Map a mock x402 "402 Payment Required" challenge into a `PaymentIntent`.

    Expected shape of `raw_402` (a deliberately small subset of the x402
    challenge — enough for the firewall to reason; the rail keeps the rest)::

        {
          "rail": "x402",                  # optional, defaults to "x402"
          "amount": "5.00",                # major-unit decimal string
          "asset": "USDC",                 # currency / token symbol
          "pay_to": "merchant_abc",        # counterparty id (settlement target)
          "pay_to_display": "Acme Search", # optional human label
          "resource": "https://api/...",   # optional: what is being paid for
        }

    The `accepts` envelope produced by some x402 servers is also accepted: if a
    top-level `accepts` list is present its first entry is used as the offer.

    Raises `ValueError` on a malformed challenge — fail loud at the boundary so
    a garbled rail response can never silently produce a zero-amount intent.
    """
    if not isinstance(raw_402, dict):
        raise ValueError("x402 challenge must be a dict")

    offer = raw_402
    accepts = raw_402.get("accepts")
    if accepts:
        if not isinstance(accepts, (list, tuple)) or not accepts:
            raise ValueError("x402 challenge 'accepts' must be a non-empty list")
        offer = accepts[0]
        if not isinstance(offer, dict):
            raise ValueError("x402 'accepts' entry must be a dict")

    amount = offer.get("amount")
    if amount is None:
        raise ValueError("x402 challenge missing 'amount'")
    asset = offer.get("asset") or offer.get("currency")
    if not asset:
        raise ValueError("x402 challenge missing 'asset'")
    pay_to = offer.get("pay_to") or offer.get("payTo") or offer.get("counterparty_id")
    if not pay_to:
        raise ValueError("x402 challenge missing 'pay_to' (counterparty)")

    money = Money.parse(str(amount), _resolve_currency(str(asset)))

    return PaymentIntent(
        agent_id=agent_id,
        principal_id=principal_id,
        mandate_id=mandate_id,
        mandate_version=mandate_version,
        rail=str(raw_402.get("rail") or offer.get("rail") or "x402"),
        amount=money,
        counterparty_id=str(pay_to),
        counterparty_display=offer.get("pay_to_display") or offer.get("display"),
        resource=offer.get("resource"),
        run_id=run_id,
        session_id=session_id,
    )


class MockFacilitator:
    """Deterministic, fund-free stand-in for an x402 settlement facilitator.

    `settle(intent)` returns `(ok, settlement_ref)`:
      * success → `(True, "x402_<deterministic-hash>")`
      * failure → `(False, None)`

    Failure can be forced two ways so callers can exercise release-on-failure
    and the retry-storm breaker without randomness:
      * `fail=True` — every settlement fails.
      * `fail_counterparties=[...]` — settlements to those counterparty ids fail.
    A per-counterparty failure can also be toggled at runtime via
    `force_failure`/`clear_failure`.

    `settle` is deterministic for a given intent: the settlement_ref is derived
    from the intent's identity (`intent_id` + nonce), so the same intent always
    yields the same ref. `call_count` records how many times `settle` was
    invoked — handy for asserting a retry storm actually hammered the rail.
    """

    def __init__(
        self,
        *,
        fail: bool = False,
        fail_counterparties: Optional[Iterable[str]] = None,
    ) -> None:
        self.fail = fail
        self._fail_counterparties: set[str] = set(fail_counterparties or ())
        self.call_count = 0
        # log of (intent_id, counterparty_id, ok) for test/debug introspection
        self.calls: list[tuple[str, str, bool]] = []

    # --- failure controls (test/demo levers) ------------------------------

    def force_failure(self, counterparty_id: str) -> None:
        """Make all future settlements to `counterparty_id` fail."""
        self._fail_counterparties.add(counterparty_id)

    def clear_failure(self, counterparty_id: str) -> None:
        """Stop forcing failure for `counterparty_id` (no-op if not set)."""
        self._fail_counterparties.discard(counterparty_id)

    def _should_fail(self, intent: PaymentIntent) -> bool:
        return self.fail or intent.counterparty_id in self._fail_counterparties

    # --- settlement -------------------------------------------------------

    @staticmethod
    def _ref_for(intent: PaymentIntent) -> str:
        """Deterministic synthetic on-chain ref for an intent."""
        seed = f"{intent.intent_id}:{intent.nonce}:{intent.amount.minor}".encode()
        return "x402_" + hashlib.sha256(seed).hexdigest()[:32]

    def settle(self, intent: PaymentIntent) -> tuple[bool, Optional[str]]:
        """Attempt settlement. Moves no funds; returns (ok, settlement_ref)."""
        self.call_count += 1
        ok = not self._should_fail(intent)
        ref = self._ref_for(intent) if ok else None
        self.calls.append((intent.intent_id, intent.counterparty_id, ok))
        return ok, ref
