"""PDP integration — fail-closed decisions + scope checks through the REAL
PolicyDecisionPoint + Ledger + MandateStore.

Covers the policy half of the firewall that the rails tests don't:
  * fail-closed: missing / revoked / expired / not-yet-valid mandate, subject &
    principal mismatch, rail-not-in-scope -> DENY (and NO reservation leaks);
  * scope checks: per_tx_max, counterparty allow / deny / glob, empty allow-list;
  * cumulative budget reserve via the real ledger -> ALLOW then DENY;
  * ALLOW carries a held reservation that commit()/release() then resolve.

Uses the builders from conftest.py. The audit sink is a tiny recorder (PDP only
calls .append via the EnforcementPoint, not directly, so the PDP tests pass a
recorder for completeness of construction).
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from curb.ledger import Ledger
from curb.models import MandateStatus, Verdict, utcnow
from curb.pdp import PolicyDecisionPoint
from curb.store import MandateStore

from conftest import eur, make_intent, make_mandate, make_scope


class _Recorder:
    def __init__(self):
        self.entries = []

    def append(self, intent, decision, outcome):
        self.entries.append((intent, decision, outcome))
        return object()


def _pdp():
    led = Ledger()
    store = MandateStore()
    pdp = PolicyDecisionPoint(led, store, _Recorder())
    return pdp, led, store


def _no_held(led: Ledger) -> bool:
    return all(r.state != "held" for r in led._reservations.values())


# --- fail-closed: mandate gates --------------------------------------------

def test_missing_mandate_denies():
    pdp, led, store = _pdp()
    # intent cites a mandate that was never put()
    m = make_mandate()
    intent = make_intent(m, counterparty_id="cp1")
    d = pdp.decide(intent)
    assert d.verdict is Verdict.DENY
    assert "mandate_missing" in d.reason
    assert _no_held(led)  # nothing reserved on a denial


def test_revoked_mandate_denies():
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(per_tx_max=eur("100.00"), cp_ids=["cp1"]))
    store.put(m)
    store.revoke(m.mandate_id, "compromised")
    d = pdp.decide(make_intent(m, counterparty_id="cp1"))
    assert d.verdict is Verdict.DENY
    assert "revoked" in d.reason
    assert _no_held(led)


def test_expired_mandate_denies():
    pdp, led, store = _pdp()
    # expired 10s ago
    m = make_mandate(
        expires_delta_s=-10,
        scope=make_scope(per_tx_max=eur("100.00"), cp_ids=["cp1"]),
    )
    store.put(m)
    d = pdp.decide(make_intent(m, counterparty_id="cp1"))
    assert d.verdict is Verdict.DENY
    assert "expired" in d.reason
    assert _no_held(led)


def test_not_yet_valid_mandate_denies():
    pdp, led, store = _pdp()
    m = make_mandate(
        not_before_delta_s=+3600,  # becomes valid in an hour
        scope=make_scope(per_tx_max=eur("100.00"), cp_ids=["cp1"]),
    )
    store.put(m)
    d = pdp.decide(make_intent(m, counterparty_id="cp1"))
    assert d.verdict is Verdict.DENY
    assert "not_yet_valid" in d.reason


def test_status_expired_value_denies():
    pdp, led, store = _pdp()
    m = make_mandate(
        status=MandateStatus.EXPIRED,
        scope=make_scope(per_tx_max=eur("100.00"), cp_ids=["cp1"]),
    )
    store.put(m)
    d = pdp.decide(make_intent(m, counterparty_id="cp1"))
    assert d.verdict is Verdict.DENY
    assert "expired" in d.reason


def test_subject_mismatch_denies():
    pdp, led, store = _pdp()
    m = make_mandate(
        subject_agent_id="agent_alice",
        scope=make_scope(per_tx_max=eur("100.00"), cp_ids=["cp1"]),
    )
    store.put(m)
    intent = make_intent(m, counterparty_id="cp1")
    intent.agent_id = "agent_mallory"  # different agent than the mandate's subject
    d = pdp.decide(intent)
    assert d.verdict is Verdict.DENY
    assert "subject_mismatch" in d.reason


def test_principal_mismatch_denies():
    pdp, led, store = _pdp()
    m = make_mandate(
        principal_id="prin_real",
        scope=make_scope(per_tx_max=eur("100.00"), cp_ids=["cp1"]),
    )
    store.put(m)
    intent = make_intent(m, counterparty_id="cp1")
    intent.principal_id = "prin_other"
    d = pdp.decide(intent)
    assert d.verdict is Verdict.DENY
    assert "principal_mismatch" in d.reason


# --- scope checks -----------------------------------------------------------

def test_rail_not_in_scope_denies():
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(rails=["taler"], per_tx_max=eur("100.00"), cp_ids=["cp1"]))
    store.put(m)
    d = pdp.decide(make_intent(m, rail="x402", counterparty_id="cp1"))
    assert d.verdict is Verdict.DENY
    assert "rail_not_in_scope" in d.reason


def test_per_tx_max_exceeded_denies():
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(per_tx_max=eur("10.00"), cp_ids=["cp1"]))
    store.put(m)
    d = pdp.decide(make_intent(m, amount=eur("10.01"), counterparty_id="cp1"))
    assert d.verdict is Verdict.DENY
    assert "per_tx_max_exceeded" in d.reason
    assert _no_held(led)


def test_per_tx_max_boundary_allows_exact():
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(per_tx_max=eur("10.00"), total_cap=eur("1000.00"), cp_ids=["cp1"]))
    store.put(m)
    d = pdp.decide(make_intent(m, amount=eur("10.00"), counterparty_id="cp1"))
    assert d.verdict is Verdict.ALLOW  # exactly at the cap is allowed


def test_counterparty_allowlist_blocks_unlisted():
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(per_tx_max=eur("100.00"), cp_mode="allow", cp_ids=["cp_good"]))
    store.put(m)
    d = pdp.decide(make_intent(m, counterparty_id="cp_evil"))
    assert d.verdict is Verdict.DENY
    assert "counterparty_not_allowed" in d.reason


def test_counterparty_empty_allowlist_is_unrestricted():
    """Documented contract (curb/policy.check_counterparty): an empty allow-list
    means 'no counterparty restriction' — it matches the frozen CounterpartyRule()
    default and the verifier's reading. To allow NOTHING, use deny + '*'."""
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(per_tx_max=eur("100.00"), total_cap=eur("1000.00"), cp_mode="allow"))
    store.put(m)
    d = pdp.decide(make_intent(m, counterparty_id="anyone"))
    assert d.verdict is Verdict.ALLOW  # unrestricted


def test_counterparty_deny_star_blocks_everyone():
    """The deny-all idiom from the policy docstring: deny mode + '*' pattern."""
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(per_tx_max=eur("100.00"), cp_mode="deny", cp_patterns=["*"]))
    store.put(m)
    d = pdp.decide(make_intent(m, counterparty_id="anyone"))
    assert d.verdict is Verdict.DENY
    assert "counterparty_denied" in d.reason


def test_counterparty_glob_allow():
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(per_tx_max=eur("100.00"), total_cap=eur("1000.00"),
                                      cp_mode="allow", cp_patterns=["api.*.example.com"]))
    store.put(m)
    ok = pdp.decide(make_intent(m, counterparty_id="api.search.example.com"))
    assert ok.verdict is Verdict.ALLOW
    bad = pdp.decide(make_intent(m, counterparty_id="api.search.evil.com"))
    assert bad.verdict is Verdict.DENY


def test_counterparty_deny_list():
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(per_tx_max=eur("100.00"), total_cap=eur("1000.00"),
                                      cp_mode="deny", cp_ids=["cp_blocked"], cp_patterns=["*.sanctioned.*"]))
    store.put(m)
    assert pdp.decide(make_intent(m, counterparty_id="cp_blocked")).verdict is Verdict.DENY
    assert pdp.decide(make_intent(m, counterparty_id="x.sanctioned.io")).verdict is Verdict.DENY
    assert pdp.decide(make_intent(m, counterparty_id="cp_fine")).verdict is Verdict.ALLOW


# --- cumulative budget via the real ledger ---------------------------------

def test_cumulative_total_budget_allows_then_denies():
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(per_tx_max=eur("10.00"), total_cap=eur("20.00"), cp_ids=["cp1"]))
    store.put(m)

    d1 = pdp.decide(make_intent(m, amount=eur("8.00"), counterparty_id="cp1"))
    d2 = pdp.decide(make_intent(m, amount=eur("8.00"), counterparty_id="cp1"))
    d3 = pdp.decide(make_intent(m, amount=eur("8.00"), counterparty_id="cp1"))  # 24 > 20

    assert d1.verdict is Verdict.ALLOW
    assert d2.verdict is Verdict.ALLOW
    assert d3.verdict is Verdict.DENY
    assert "budget_exceeded" in d3.reason
    # the two ALLOWs each hold a reservation; the DENY holds nothing
    assert d1.reservation_id and d2.reservation_id
    assert d3.reservation_id is None


def test_allow_reservation_can_be_committed_and_released():
    pdp, led, store = _pdp()
    m = make_mandate(scope=make_scope(per_tx_max=eur("100.00"), total_cap=eur("100.00"), cp_ids=["cp1"]))
    store.put(m)

    d = pdp.decide(make_intent(m, amount=eur("5.00"), counterparty_id="cp1"))
    assert d.verdict is Verdict.ALLOW and d.reservation_id
    pdp.commit(d.reservation_id, "x402_ref_xyz")
    assert led.get(d.reservation_id).state == "committed"

    d2 = pdp.decide(make_intent(m, amount=eur("7.00"), counterparty_id="cp1"))
    pdp.release(d2.reservation_id)
    assert led.get(d2.reservation_id).state == "released"


# --- mandate versioning -----------------------------------------------------

def test_decide_loads_exact_cited_version():
    pdp, led, store = _pdp()
    base = make_scope(per_tx_max=eur("5.00"), total_cap=eur("1000.00"), cp_ids=["cp1"])
    m_v1 = make_mandate(version=1, scope=base)
    store.put(m_v1)
    # v2 of the same mandate id, tighter? no — looser per_tx, but intent cites v1.
    looser = make_scope(per_tx_max=eur("500.00"), total_cap=eur("1000.00"), cp_ids=["cp1"])
    m_v2 = m_v1.model_copy(update={"version": 2, "scope": looser})
    store.put(m_v2)

    # intent pins version 1 -> the 5.00 ceiling applies, 10.00 must DENY
    intent = make_intent(m_v1, amount=eur("10.00"), counterparty_id="cp1")
    intent.mandate_version = 1
    d = pdp.decide(intent)
    assert d.verdict is Verdict.DENY
    assert "per_tx_max_exceeded" in d.reason
