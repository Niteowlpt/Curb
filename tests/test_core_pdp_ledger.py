"""Unit tests for the backend-core modules: ledger (two-phase budget),
store (versioned mandates), policy (scope checks), and pdp (decide/commit/
release fail-closed wiring).

These use the shared builders in conftest.py and depend only on the frozen
model. They cover the wedge invariants explicitly: no double-debit, idempotent
commit, auto-freed budget on release, and correctness under concurrency.
"""
from __future__ import annotations

import threading
import time
from datetime import timedelta

import pytest

from curb.ledger import Ledger, ReservationResult
from curb.models import MandateStatus, Verdict, Window, utcnow
from curb.pdp import PolicyDecisionPoint
from curb.store import MandateStore


class _NullAudit:
    """The PDP only needs an audit object to construct; decide() never appends
    (the enforcement point owns the single append)."""

    def append(self, intent, decision, outcome):  # pragma: no cover - unused
        return None


@pytest.fixture
def core(mk_scope, mk_mandate, mk_intent):
    """A fresh ledger + store + pdp wired together, plus the builders."""
    ledger = Ledger()
    store = MandateStore()
    pdp = PolicyDecisionPoint(ledger, store, _NullAudit())
    return ledger, store, pdp


# --- PDP: ALLOW / DENY basics ----------------------------------------------


def test_allow_within_budget(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(per_tx_max=eur_money("100.00"), total_cap=eur_money("100.00")))
    store.put(m)
    d = pdp.decide(mk_intent(m, amount=eur_money("5.00")))
    assert d.verdict is Verdict.ALLOW
    assert d.reservation_id is not None
    assert d.reason == "allow"


def test_per_tx_max_denies(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(per_tx_max=eur_money("100.00")))
    store.put(m)
    d = pdp.decide(mk_intent(m, amount=eur_money("150.00")))
    assert d.verdict is Verdict.DENY
    assert "per_tx_max_exceeded" in d.reason
    assert d.reservation_id is None


def test_empty_counterparty_allowrule_is_unrestricted(core, mk_scope, mk_mandate, mk_intent, eur_money):
    """Frozen-model default CounterpartyRule() (allow + empty) permits any cp."""
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")))  # default cp rule
    store.put(m)
    d = pdp.decide(mk_intent(m, counterparty_id="anyone_at_all", amount=eur_money("1.00")))
    assert d.verdict is Verdict.ALLOW


# --- PDP: mandate fail-closed gates ----------------------------------------


def test_missing_mandate_denies(core, mk_scope, mk_mandate, mk_intent):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope())  # NOT stored
    d = pdp.decide(mk_intent(m))
    assert d.verdict is Verdict.DENY
    assert d.reason.startswith("mandate_missing")


def test_revoked_mandate_denies(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")))
    store.put(m)
    store.revoke(m.mandate_id, "compromised")
    d = pdp.decide(mk_intent(m, amount=eur_money("1.00")))
    assert d.verdict is Verdict.DENY
    assert d.reason == "mandate_revoked"


def test_expired_mandate_denies(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")), expires_delta_s=-10)
    store.put(m)
    d = pdp.decide(mk_intent(m, amount=eur_money("1.00")))
    assert d.verdict is Verdict.DENY
    assert d.reason == "mandate_expired"


def test_not_yet_valid_mandate_denies(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")), not_before_delta_s=600)
    store.put(m)
    d = pdp.decide(mk_intent(m, amount=eur_money("1.00")))
    assert d.verdict is Verdict.DENY
    assert d.reason == "mandate_not_yet_valid"


def test_rail_not_in_scope_denies(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00"), rails=["x402"]))
    store.put(m)
    d = pdp.decide(mk_intent(m, rail="ach", amount=eur_money("1.00")))
    assert d.verdict is Verdict.DENY
    assert d.reason == "rail_not_in_scope:ach"


def test_subject_mismatch_denies(core, mk_scope, mk_mandate, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")), subject_agent_id="agent_a")
    store.put(m)
    from conftest import make_intent  # build an intent for a different agent
    intent = make_intent(m, amount=eur_money("1.00"))
    intent = intent.model_copy(update={"agent_id": "agent_other"})
    d = pdp.decide(intent)
    assert d.verdict is Verdict.DENY
    assert d.reason.startswith("subject_mismatch")


# --- PDP: counterparty rules -----------------------------------------------


def test_counterparty_allow_glob(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00"), cp_mode="allow", cp_patterns=["merchant_*"]))
    store.put(m)
    assert pdp.decide(mk_intent(m, counterparty_id="merchant_api_co", amount=eur_money("1.00"))).verdict is Verdict.ALLOW
    assert pdp.decide(mk_intent(m, counterparty_id="evil_co", amount=eur_money("1.00"))).verdict is Verdict.DENY


def test_counterparty_deny_list(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00"), cp_mode="deny", cp_ids=["blocked_co"]))
    store.put(m)
    assert pdp.decide(mk_intent(m, counterparty_id="blocked_co", amount=eur_money("1.00"))).verdict is Verdict.DENY
    assert pdp.decide(mk_intent(m, counterparty_id="other_co", amount=eur_money("1.00"))).verdict is Verdict.ALLOW


# --- Ledger: two-phase invariants ------------------------------------------


def test_cumulative_budget_blocks_over_cap(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")))
    store.put(m)
    d1 = pdp.decide(mk_intent(m, amount=eur_money("60.00")))
    assert d1.verdict is Verdict.ALLOW
    pdp.commit(d1.reservation_id, "ref1")
    d2 = pdp.decide(mk_intent(m, amount=eur_money("50.00")))
    assert d2.verdict is Verdict.DENY
    assert "budget_exceeded" in d2.reason


def test_release_frees_budget(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")))
    store.put(m)
    d1 = pdp.decide(mk_intent(m, amount=eur_money("60.00")))
    assert d1.verdict is Verdict.ALLOW
    pdp.release(d1.reservation_id)
    # full budget available again
    d2 = pdp.decide(mk_intent(m, amount=eur_money("100.00")))
    assert d2.verdict is Verdict.ALLOW
    assert ledger.consumed(m.mandate_id, "EUR", Window.TOTAL) == 10000


def test_commit_idempotent_on_intent(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")))
    store.put(m)
    intent = mk_intent(m, amount=eur_money("40.00"))
    d = pdp.decide(intent)
    pdp.commit(d.reservation_id, "ref")
    pdp.commit(d.reservation_id, "ref")  # second commit is a no-op
    assert ledger.consumed(m.mandate_id, "EUR", Window.TOTAL) == 4000


def test_no_double_debit_commit_after_release_raises(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")))
    store.put(m)
    d = pdp.decide(mk_intent(m, amount=eur_money("60.00")))
    pdp.release(d.reservation_id)
    with pytest.raises(ValueError):
        pdp.commit(d.reservation_id, "ref")
    # budget fully returned: a fresh 100 fits
    assert pdp.decide(mk_intent(m, amount=eur_money("100.00"))).verdict is Verdict.ALLOW


def test_release_idempotent(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")))
    store.put(m)
    d = pdp.decide(mk_intent(m, amount=eur_money("5.00")))
    pdp.release(d.reservation_id)
    pdp.release(d.reservation_id)  # no raise


def test_auto_expiry_frees_budget(mk_scope, mk_mandate, mk_intent, eur_money):
    """A held reservation past its TTL stops counting against the cap."""
    ledger = Ledger(hold_ttl_seconds=0)  # holds expire immediately
    store = MandateStore()
    pdp = PolicyDecisionPoint(ledger, store, _NullAudit())
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100.00")))
    store.put(m)
    d1 = pdp.decide(mk_intent(m, amount=eur_money("100.00")))
    assert d1.verdict is Verdict.ALLOW  # reserved, but TTL=0 so already stale
    time.sleep(0.01)
    # next reserve expires the stale hold and gets the full budget back
    d2 = pdp.decide(mk_intent(m, amount=eur_money("100.00")))
    assert d2.verdict is Verdict.ALLOW


# --- Ledger: velocity / concurrency ----------------------------------------


def test_velocity_cap(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("1000.00"), velocity_max_count=2))
    store.put(m)
    assert pdp.decide(mk_intent(m, amount=eur_money("1.00"))).verdict is Verdict.ALLOW
    assert pdp.decide(mk_intent(m, amount=eur_money("1.00"))).verdict is Verdict.ALLOW
    d3 = pdp.decide(mk_intent(m, amount=eur_money("1.00")))
    assert d3.verdict is Verdict.DENY
    assert "velocity_exceeded" in d3.reason


def test_concurrency_cap_and_release(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("1000.00"), concurrency_max=1))
    store.put(m)
    d1 = pdp.decide(mk_intent(m, amount=eur_money("1.00")))
    assert d1.verdict is Verdict.ALLOW
    d2 = pdp.decide(mk_intent(m, amount=eur_money("1.00")))
    assert d2.verdict is Verdict.DENY
    assert "concurrency_exceeded" in d2.reason
    pdp.release(d1.reservation_id)  # free the in-flight slot
    assert pdp.decide(mk_intent(m, amount=eur_money("1.00"))).verdict is Verdict.ALLOW


# --- Ledger: retry-storm circuit breaker -----------------------------------


def test_circuit_breaker_opens_and_denies(core, mk_scope, mk_mandate, mk_intent, eur_money):
    ledger, store, pdp = core
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("1000.00")))
    store.put(m)
    agent, cp = m.subject_agent_id, "merchant_api_co"
    opened = False
    for _ in range(3):
        opened = ledger.record_settlement_failure(agent, cp)
    assert opened is True
    assert ledger.breaker_is_open(agent, cp) is True
    d = pdp.decide(mk_intent(m, counterparty_id=cp, amount=eur_money("1.00")))
    assert d.verdict is Verdict.DENY
    assert d.reason == "retry_storm_breaker_open"


def test_circuit_breaker_success_resets(core, mk_scope, mk_mandate, eur_money):
    ledger, store, pdp = core
    agent, cp = "agent_buyer", "merchant_api_co"
    ledger.record_settlement_failure(agent, cp)
    ledger.record_settlement_failure(agent, cp)
    ledger.record_settlement_success(agent, cp)  # clears streak
    # one more failure should NOT open (streak was reset)
    assert ledger.record_settlement_failure(agent, cp) is False
    assert ledger.breaker_is_open(agent, cp) is False


# --- Store: versioning + revocation ----------------------------------------


def test_store_versioning(mk_scope, mk_mandate):
    store = MandateStore()
    m1 = mk_mandate(scope=mk_scope(), version=1)
    store.put(m1)
    m2 = mk_mandate(scope=mk_scope(), version=2)
    m2 = m2.model_copy(update={"mandate_id": m1.mandate_id})
    store.put(m2)
    assert store.get(m1.mandate_id).version == 2  # latest
    assert store.get(m1.mandate_id, 1).version == 1  # exact
    assert store.get(m1.mandate_id, 1).status is MandateStatus.SUPERSEDED


def test_store_revoke(mk_scope, mk_mandate):
    store = MandateStore()
    m = mk_mandate(scope=mk_scope())
    store.put(m)
    store.revoke(m.mandate_id, "leaked key")
    assert store.is_revoked(m.mandate_id)
    assert store.revocation_reason(m.mandate_id) == "leaked key"
    assert store.get(m.mandate_id).status is MandateStatus.REVOKED


# --- concurrency: the atomicity guarantee ----------------------------------


def test_concurrent_budget_is_atomic(mk_scope, mk_mandate, mk_intent, eur_money):
    """20 threads each reserve 1 EUR against a 10 EUR total cap: exactly 10 win.

    This is the property that a naive check-then-write ledger would violate.
    """
    ledger = Ledger()
    store = MandateStore()
    pdp = PolicyDecisionPoint(ledger, store, _NullAudit())
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("10.00")))
    store.put(m)

    verdicts: list[Verdict] = []
    lock = threading.Lock()

    def worker():
        d = pdp.decide(mk_intent(m, amount=eur_money("1.00")))
        with lock:
            verdicts.append(d.verdict)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    allows = sum(1 for v in verdicts if v is Verdict.ALLOW)
    assert allows == 10
    assert ledger.consumed(m.mandate_id, "EUR", Window.TOTAL) == 1000


def test_concurrent_concurrency_cap_is_atomic(mk_scope, mk_mandate, mk_intent, eur_money):
    """20 threads, concurrency_max=1: exactly one holds at a time."""
    ledger = Ledger()
    store = MandateStore()
    pdp = PolicyDecisionPoint(ledger, store, _NullAudit())
    m = mk_mandate(scope=mk_scope(total_cap=eur_money("100000.00"), concurrency_max=1))
    store.put(m)

    verdicts: list[Verdict] = []
    lock = threading.Lock()

    def worker():
        d = pdp.decide(mk_intent(m, amount=eur_money("1.00")))
        with lock:
            verdicts.append(d.verdict)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(1 for v in verdicts if v is Verdict.ALLOW) == 1


def test_reservation_result_shape():
    """ReservationResult is the (ok, reservation, reason) contract type."""
    rr = ReservationResult(ok=False, reservation=None, reason="x")
    assert rr.ok is False and rr.reservation is None and rr.reason == "x"
