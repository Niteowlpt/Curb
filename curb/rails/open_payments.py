"""Mock Open Payments (Interledger) rail adapter.

Two jobs (mirrors `curb.rails.x402`):

  1. `build_intent_from_quote` — turn an Open Payments **QUOTE** into the
     rail-neutral `PaymentIntent` the PDP reasons about. Curb governs the
     **sender** spend, so the intent's amount is taken from the quote's
     `debitAmount` (what leaves the sender), not `receiveAmount`.
  2. `OpenPaymentsSettler.settle` — a deterministic, fund-free stand-in for the
     step that creates the OUTGOING-PAYMENT on the sender's resource server. It
     moves NO money; it returns a synthetic settlement reference on success, or a
     failure so we can exercise `release`-on-failure and the retry-storm breaker.

PROD: swap `OpenPaymentsSettler` for the real Interledger `open-payments` client.
The actual swap is: the client creates an **outgoing payment** on the sender's
account servicing entity (ASE) against an already-authorized **GNAP grant**, and
returns the outgoing-payment resource id (a URL) as the `settlement_ref`. Curb
NEVER custodies funds — it only authorises and records *above* the GNAP grant
limits the OP authorization server enforces; the ASE moves the money and hands
back the outgoing-payment URL.
"""
from __future__ import annotations

import hashlib
from typing import Iterable, Optional

from curb.models import CURRENCY_EXPONENT, Money, PaymentIntent


def build_intent_from_quote(
    quote: dict,
    mandate_id: str,
    agent_id: str,
    principal_id: str,
    *,
    mandate_version: int = 1,
    run_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> PaymentIntent:
    """Map an Open Payments QUOTE into a `PaymentIntent`.

    Expected shape of `quote` (the subset of a real OP quote the firewall needs;
    the rail keeps the rest)::

        {
          "id":            "https://sender-ase.example/quotes/abc",
          "walletAddress": "https://sender-ase.example/alice",
          "receiver":      "https://payee-ase.example/incoming-payments/xyz",
          "debitAmount":   {"value": "2600", "assetCode": "USD", "assetScale": 2},
          "receiveAmount": {"value": "2600", "assetCode": "USD", "assetScale": 2}
        }

    Curb governs the SENDER spend, so the intent amount is built from
    `debitAmount` — what is debited from the sender — never `receiveAmount`.

    Amount handling: Open Payments ships amounts already in **minor units** as a
    string `value` plus an `assetScale`. We build `Money` DIRECTLY from those
    minor units — we do NOT call `Money.parse` (which expects a *major*-unit
    decimal and would re-multiply by 10**exponent).

    Exactness guard (critical): the quote's `assetScale` MUST equal Curb's
    `CURRENCY_EXPONENT[currency]`. An unknown currency, or a scale that disagrees
    with Curb's known exponent, raises `ValueError` — this prevents silently
    misreading the minor-unit value (e.g. reading a 6-dp USDC amount as if it
    were 2-dp).

    Raises `ValueError` on a malformed quote — fail loud at the boundary (like
    x402) so a garbled rail response can never silently produce a wrong-amount
    intent.
    """
    if not isinstance(quote, dict):
        raise ValueError("Open Payments quote must be a dict")

    debit = quote.get("debitAmount")
    if not isinstance(debit, dict):
        raise ValueError("Open Payments quote missing/invalid 'debitAmount'")

    value = debit.get("value")
    if value is None:
        raise ValueError("Open Payments debitAmount missing 'value'")
    asset_code = debit.get("assetCode")
    if not asset_code:
        raise ValueError("Open Payments debitAmount missing 'assetCode'")
    asset_scale = debit.get("assetScale")
    if asset_scale is None:
        raise ValueError("Open Payments debitAmount missing 'assetScale'")

    currency = str(asset_code).upper()
    expected_scale = CURRENCY_EXPONENT.get(currency)
    if expected_scale is None:
        raise ValueError(
            f"unknown currency {currency!r}; add it to CURRENCY_EXPONENT"
        )
    if int(asset_scale) != expected_scale:
        raise ValueError(
            f"assetScale {asset_scale} != CURRENCY_EXPONENT[{currency!r}]="
            f"{expected_scale}; refusing to misread minor units"
        )

    # value is already in minor units — build Money directly (NOT Money.parse).
    minor = int(value)
    money = Money(currency=currency, minor=minor)

    receiver = quote.get("receiver")
    if not receiver:
        raise ValueError("Open Payments quote missing 'receiver'")

    return PaymentIntent(
        agent_id=agent_id,
        principal_id=principal_id,
        mandate_id=mandate_id,
        mandate_version=mandate_version,
        rail="open_payments",
        amount=money,
        counterparty_id=str(receiver),
        resource=str(receiver),
        run_id=run_id,
        session_id=session_id,
    )


class OpenPaymentsSettler:
    """Deterministic, fund-free stand-in for an Open Payments outgoing-payment
    creation step.

    `settle(intent)` returns `(ok, settlement_ref)`:
      * success (no client) → `(True, "op_<deterministic-hash>")`
      * success (with client) → `(True, <outgoing-payment id from the client>)`
      * failure → `(False, None)`

    Mirrors `MockFacilitator`'s failure surface exactly so the same retry-storm
    and release-on-failure tests apply:
      * `fail=True` — every settlement fails.
      * `fail_counterparties=[...]` — settlements to those counterparty ids fail.
    A per-counterparty failure can also be toggled at runtime via
    `force_failure`/`clear_failure`.

    When `client` is None (OFFLINE / tests), `settle` returns a deterministic
    synthetic ref derived from the intent identity. When a `client` is injected,
    `settle` delegates to `client.create_outgoing_payment(intent)` and reads the
    returned resource's `id` (the outgoing-payment URL) as the `settlement_ref`.

    The settler MUST NOT touch the retry-storm breaker. The breaker is fed
    ONLY by core (`pdp.release`); a past double-count bug came from rails feeding
    it as well, which opened the circuit after half as many failures.

    `call_count` records how many times `settle` was invoked — handy for
    asserting a retry storm actually hammered the rail.
    """

    def __init__(
        self,
        client=None,  # duck-typed: .create_outgoing_payment(intent) -> resource
        *,
        fail: bool = False,
        fail_counterparties: Optional[Iterable[str]] = None,
    ) -> None:
        self.client = client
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
        """Deterministic synthetic outgoing-payment ref for an intent."""
        seed = f"{intent.intent_id}:{intent.nonce}:{intent.amount.minor}".encode()
        return "op_" + hashlib.sha256(seed).hexdigest()[:32]

    def settle(self, intent: PaymentIntent) -> tuple[bool, Optional[str]]:
        """Attempt settlement. Moves no funds; returns (ok, settlement_ref).

        Does NOT touch the breaker — core (pdp.release) is the sole feeder.
        """
        self.call_count += 1

        if self._should_fail(intent):
            self.calls.append((intent.intent_id, intent.counterparty_id, False))
            return False, None

        if self.client is not None:
            # PROD: the real Interledger open-payments client creates the
            # outgoing payment against the sender ASE under an authorized GNAP
            # grant and returns the outgoing-payment resource (whose id is its
            # URL). We read that id as the settlement_ref. Curb holds no funds.
            resource = self.client.create_outgoing_payment(intent)
            ref = getattr(resource, "id", None)
            if ref is None and isinstance(resource, dict):
                ref = resource.get("id")
            self.calls.append((intent.intent_id, intent.counterparty_id, True))
            return True, ref

        # OFFLINE / test path: deterministic synthetic ref.
        ref = self._ref_for(intent)
        self.calls.append((intent.intent_id, intent.counterparty_id, True))
        return True, ref
