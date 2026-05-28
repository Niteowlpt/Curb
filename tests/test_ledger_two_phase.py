"""Two-phase budget ledger edge cases — the novel core of Curb.

These are integration-grade correctness tests for the reserve→commit/release
primitive owned by backend-core (curb/ledger.py). They target the properties
the design promises and that a payment firewall MUST hold:

  * no double-debit: a released hold returns budget exactly once;
  * idempotent commit: settling the same intent twice never debits twice;
  * correct caps under CONCURRENCY: two simultaneous reserves cannot both pass a
    cap that only fits one (the headline claim — exercised with real threads);
  * auto-expiry: a stranded hold stops counting against budget after its TTL;
  * release/commit state-machine guards (can't commit-then-release, etc.).

We build intents/scopes directly (no PDP) so these isolate the ledger.
"""
from __future__ import annotations

import threading

import pytest

from curb.ledger import Ledger
from curb.models import (
    BudgetCap,
    Money,
    PaymentIntent,
    Scope,
    Window,
)


def _usdc(major: str) -> Money:
    return Money.parse(major, "USDC")


def _scope(total: str = "100", **kw) -> Scope:
    return Scope(
        rails=["x402"],
        per_tx_max=_usdc("1000"),
        budgets=[BudgetCap(window=Window.TOTAL, cap=_usdc(total))],
        **kw,
    )


def _intent(mandate_id: str = "mnd_led", amount: str = "5", run_id: str | None = "run1") -> PaymentIntent:
    return PaymentIntent(
        agent_id="agent_led",
        principal_id="prin_led",
        mandate_id=mandate_id,
        amount=_usdc(amount),
        counterparty_id="cp_led",
        run_id=run_id,
    )


# --- reserve / commit / release happy path ---------------------------------

def test_reserve_then_commit_consumes_budget():
    led = Ledger()
    scope = _scope(total="100")
    r = led.reserve(_intent(amount="10"), scope)
    assert r.ok and r.reservation is not None
    # a held reservation already counts against budget
    assert led.consumed("mnd_led", "USDC", Window.TOTAL) == 10_000_000
    led.commit(r.reservation.reservation_id, "x402_ref_1")
    assert led.get(r.reservation.reservation_id).state == "committed"
    # committed still counts
    assert led.consumed("mnd_led", "USDC", Window.TOTAL) == 10_000_000


def test_release_returns_budget_no_double_debit():
    led = Ledger()
    scope = _scope(total="100")
    r = led.reserve(_intent(amount="40"), scope)
    rid = r.reservation.reservation_id
    assert led.consumed("mnd_led", "USDC", Window.TOTAL) == 40_000_000
    led.release(rid)
    # budget fully returned
    assert led.consumed("mnd_led", "USDC", Window.TOTAL) == 0
    assert led.get(rid).state == "released"
    # releasing again is idempotent — no exception, still 0 consumed
    led.release(rid)
    assert led.consumed("mnd_led", "USDC", Window.TOTAL) == 0


def test_release_frees_budget_for_a_subsequent_reserve():
    """The anti-double-debit property in budget terms: a released hold must not
    permanently subtract from the cap."""
    led = Ledger()
    scope = _scope(total="10")  # only room for one 8-unit spend at a time
    r1 = led.reserve(_intent(amount="8"), scope)
    assert r1.ok
    # second 8 would exceed 10 while the first is held
    r2 = led.reserve(_intent(amount="8"), scope)
    assert not r2.ok and "budget_exceeded" in r2.reason
    # release the first, the second now fits
    led.release(r1.reservation.reservation_id)
    r3 = led.reserve(_intent(amount="8"), scope)
    assert r3.ok


# --- idempotent commit ------------------------------------------------------

def test_commit_is_idempotent_no_double_debit():
    led = Ledger()
    scope = _scope(total="100")
    r = led.reserve(_intent(amount="30"), scope)
    rid = r.reservation.reservation_id
    led.commit(rid, "x402_ref_A")
    led.commit(rid, "x402_ref_A")  # retried settlement — must be a no-op
    led.commit(rid, "x402_ref_B")  # even a different ref must not re-debit
    assert led.get(rid).state == "committed"
    assert led.consumed("mnd_led", "USDC", Window.TOTAL) == 30_000_000


def test_commit_unknown_reservation_raises():
    led = Ledger()
    with pytest.raises(KeyError):
        led.commit("rsv_does_not_exist", "ref")


# --- state-machine guards ---------------------------------------------------

def test_cannot_commit_a_released_reservation():
    led = Ledger()
    r = led.reserve(_intent(amount="5"), _scope())
    rid = r.reservation.reservation_id
    led.release(rid)
    with pytest.raises(ValueError):
        led.commit(rid, "ref")


def test_cannot_release_a_committed_reservation():
    led = Ledger()
    r = led.reserve(_intent(amount="5"), _scope())
    rid = r.reservation.reservation_id
    led.commit(rid, "ref")
    with pytest.raises(ValueError):
        led.release(rid)


def test_release_unknown_reservation_raises():
    led = Ledger()
    with pytest.raises(KeyError):
        led.release("rsv_nope")


# --- auto-expiry ------------------------------------------------------------

def test_stale_hold_expires_and_frees_budget():
    """A hold past its TTL stops counting, so a crashed agent can't strand
    budget. We set a 0s TTL so the next ledger op expires it."""
    led = Ledger(hold_ttl_seconds=0)
    scope = _scope(total="10")
    r1 = led.reserve(_intent(amount="8"), scope)
    assert r1.ok
    # The next reserve runs _expire_stale first; the 0-TTL hold above is now
    # stale, so its 8 units no longer block this 8-unit reserve.
    r2 = led.reserve(_intent(amount="8"), scope)
    assert r2.ok, f"expected the stale hold to free budget, got: {r2.reason}"
    assert led.get(r1.reservation.reservation_id).state == "expired"


# --- non-positive guard -----------------------------------------------------

def test_zero_amount_is_rejected():
    led = Ledger()
    r = led.reserve(_intent(amount="0"), _scope())
    assert not r.ok and r.reason == "non_positive_amount"


# --- concurrency: the headline claim ---------------------------------------

def test_concurrent_reserves_cannot_oversubscribe_a_cap():
    """20 threads race to reserve 10 USDC each against a 100 USDC TOTAL cap.
    The two-phase ledger holds budget inside its lock, so AT MOST 10 can win and
    the committed total can never exceed the cap — no oversubscription."""
    led = Ledger()
    cap_units = 100
    per = 10
    scope = Scope(
        rails=["x402"],
        per_tx_max=_usdc("1000"),
        budgets=[BudgetCap(window=Window.TOTAL, cap=_usdc(str(cap_units)))],
    )

    results: list[bool] = []
    res_lock = threading.Lock()
    barrier = threading.Barrier(20)

    def worker(i: int):
        barrier.wait()  # maximize contention: everyone reserves at once
        r = led.reserve(_intent(mandate_id="mnd_race", amount=str(per)), scope)
        with res_lock:
            results.append(r.ok)
        if r.ok:
            led.commit(r.reservation.reservation_id, f"ref_{i}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    wins = sum(1 for ok in results if ok)
    # exactly cap/per may pass; never more (the invariant). Allow <= in case the
    # scheduler is unkind, but assert it never OVER-subscribes.
    assert wins <= cap_units // per, f"oversubscribed: {wins} wins for cap {cap_units}/{per}"
    assert wins == cap_units // per, f"expected {cap_units // per} wins, got {wins}"
    # committed budget never exceeds the cap
    consumed_units = led.consumed("mnd_race", "USDC", Window.TOTAL) // 1_000_000
    assert consumed_units <= cap_units
    assert consumed_units == wins * per


def test_concurrent_commit_release_of_same_intent_no_double_debit():
    """Two reservations exist for the SAME intent_id; one commits and one
    releases concurrently. Idempotency-by-intent must ensure only one debit
    survives (the ledger collapses the second commit into a release)."""
    led = Ledger()
    scope = _scope(total="1000")
    intent = _intent(amount="7")
    # Two holds carrying the same intent_id (e.g. a retried reserve).
    r_a = led.reserve(intent, scope)
    r_b = led.reserve(intent, scope)
    assert r_a.ok and r_b.ok
    rid_a = r_a.reservation.reservation_id
    rid_b = r_b.reservation.reservation_id

    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def commit_a():
        try:
            barrier.wait()
            led.commit(rid_a, "ref_a")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    def commit_b():
        try:
            barrier.wait()
            led.commit(rid_b, "ref_b")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    t1, t2 = threading.Thread(target=commit_a), threading.Thread(target=commit_b)
    t1.start(); t2.start(); t1.join(); t2.join()

    assert not errors, f"unexpected errors: {errors}"
    states = sorted([led.get(rid_a).state, led.get(rid_b).state])
    # exactly one committed, the other collapsed to released (no double debit)
    assert states == ["committed", "released"], states
    # only ONE 7-unit debit survives
    assert led.consumed("mnd_led", "USDC", Window.TOTAL) == 7_000_000
