"""Integration: rails EnforcementPoint driving the REAL backend-core PDP.

Unlike test_rails_enforcement.py (which uses fakes for isolation), this wires
the genuine PolicyDecisionPoint + Ledger + MandateStore so we prove the rails
layer integrates with core. Most tests use a tiny recording-fake AuditSink to
keep assertions on the rails behaviour; the final test
(`test_real_audit_chain_verifies`) drives the REAL backend-audit AuditLog +
Verifier to prove the EnforcementPoint's one-append-per-pay produces a chain the
verifier accepts. test-engineer's end-to-end demo exercises the full stack too.

These tests double as executable documentation of the three DoD scenarios from
the rails side: within-budget ALLOW, over-budget DENY, retry-storm DENY.
"""
from __future__ import annotations

from datetime import timedelta

from curb.enforcement import EnforcementPoint
from curb.ledger import BREAKER_MAX_FAILURES, Ledger
from curb.models import (
    BudgetCap,
    CounterpartyRule,
    Mandate,
    Money,
    PaymentIntent,
    Scope,
    Verdict,
    Window,
    utcnow,
)
from curb.pdp import PolicyDecisionPoint
from curb.rails import MockFacilitator
from curb.store import MandateStore


class RecordingAudit:
    def __init__(self):
        self.entries = []

    def append(self, intent, decision, outcome):
        self.entries.append((intent, decision, outcome))
        return object()


def _mandate(*, per_tx="10.00", total="20.00", currency="USDC", agent="agent_1", principal="user_1"):
    scope = Scope(
        rails=["x402"],
        per_tx_max=Money.parse(per_tx, currency),
        budgets=[BudgetCap(window=Window.TOTAL, cap=Money.parse(total, currency))],
        # Name permitted counterparties explicitly; "*" allows any. (An empty
        # allow-list is now permissive/unrestricted per policy.py, so this is
        # belt-and-braces — it documents intent and pins the allowed set.)
        counterparties=CounterpartyRule(mode="allow", patterns=["*"]),
    )
    return Mandate(
        principal_id=principal,
        subject_agent_id=agent,
        expires_at=utcnow() + timedelta(days=1),
        scope=scope,
    )


def _intent(mandate, *, amount="5.00", currency="USDC", counterparty="merchant_abc"):
    return PaymentIntent(
        agent_id=mandate.subject_agent_id,
        principal_id=mandate.principal_id,
        mandate_id=mandate.mandate_id,
        mandate_version=mandate.version,
        amount=Money.parse(amount, currency),
        counterparty_id=counterparty,
    )


def _stack(facilitator):
    ledger = Ledger()
    store = MandateStore()
    pdp = PolicyDecisionPoint(ledger, store, RecordingAudit())
    audit = RecordingAudit()
    ep = EnforcementPoint(pdp, facilitator, audit)
    return ep, pdp, ledger, store, audit


def test_within_budget_allows_and_commits():
    """Scenario 1: within budget -> ALLOW, mock settle, committed, 1 audit entry."""
    ep, pdp, ledger, store, audit = _stack(MockFacilitator())
    m = _mandate()
    store.put(m)

    result = ep.pay(_intent(m, amount="5.00"))

    assert result["verdict"] == "ALLOW"
    assert result["settlement_ref"].startswith("x402_")
    assert len(audit.entries) == 1
    assert audit.entries[0][2].state == "settled"
    # budget actually consumed (committed hold counts)
    assert ledger.consumed(m.mandate_id, "USDC", Window.TOTAL) == 5_000_000


def test_over_per_tx_denies_nothing_settled():
    """Scenario 2a: per-tx cap exceeded -> DENY, facilitator untouched."""
    fac = MockFacilitator()
    ep, pdp, ledger, store, audit = _stack(fac)
    m = _mandate(per_tx="10.00")
    store.put(m)

    result = ep.pay(_intent(m, amount="50.00"))  # > 10.00 per-tx

    assert result["verdict"] == "DENY"
    assert result["settlement_ref"] is None
    assert fac.call_count == 0
    assert len(audit.entries) == 1
    assert audit.entries[0][2].state == "refused"


def test_cumulative_budget_denies_third_tx():
    """Scenario 2b: cumulative TOTAL cap -> third spend over the cap DENIES."""
    ep, pdp, ledger, store, audit = _stack(MockFacilitator())
    m = _mandate(per_tx="10.00", total="20.00")
    store.put(m)

    r1 = ep.pay(_intent(m, amount="8.00"))   # 8 committed
    r2 = ep.pay(_intent(m, amount="8.00"))   # 16 committed
    r3 = ep.pay(_intent(m, amount="8.00"))   # 24 > 20 -> DENY

    assert (r1["verdict"], r2["verdict"], r3["verdict"]) == ("ALLOW", "ALLOW", "DENY")
    assert ledger.consumed(m.mandate_id, "USDC", Window.TOTAL) == 16_000_000
    assert len(audit.entries) == 3  # one per pay(), always


def test_retry_storm_opens_breaker_then_denies():
    """Scenario 3 (full, end-to-end through ep.pay):

      * The first BREAKER_MAX_FAILURES forced-failure pays each ALLOW → settle
        fails → hold released (budget never consumed). The Nth failure opens the
        circuit for (agent, counterparty).
      * Every subsequent pay short-circuits to DENY at decide() (breaker open),
        without ever touching the facilitator.

    The breaker is fed entirely by core: pdp.release() (called by the
    EnforcementPoint on each settlement failure) records the failure against the
    ledger via record_settlement_failure_for(reservation_id). The rails layer
    deliberately does NOT also record it — that would double-count and open the
    circuit after only BREAKER_MAX_FAILURES/2 failures.
    """
    fac = MockFacilitator(fail_counterparties=["flaky_cp"])
    ep, pdp, ledger, store, audit = _stack(fac)
    m = _mandate(per_tx="10.00", total="100.00")
    store.put(m)

    intent_a = _intent(m, amount="5.00", counterparty="flaky_cp")
    agent, cp = intent_a.agent_id, intent_a.counterparty_id

    # 1. Drive exactly BREAKER_MAX_FAILURES forced failures.
    for _ in range(BREAKER_MAX_FAILURES):
        r = ep.pay(_intent(m, amount="5.00", counterparty="flaky_cp"))
        assert r["verdict"] == "ALLOW"        # decided ALLOW...
        assert r["settlement_ref"] is None    # ...but the rail failed
    settle_calls_after_failures = fac.call_count

    # The streak has opened the circuit.
    assert ledger.breaker_is_open(agent, cp) is True

    # 2. Next attempts are DENIED at decide(), facilitator untouched.
    r_denied = ep.pay(_intent(m, amount="5.00", counterparty="flaky_cp"))
    assert r_denied["verdict"] == "DENY"
    assert "breaker" in r_denied["reason"] or "retry_storm" in r_denied["reason"]
    assert fac.call_count == settle_calls_after_failures  # no new settle attempt

    # Budget was never consumed (all holds released; denied pays never reserved).
    assert ledger.consumed(m.mandate_id, "USDC", Window.TOTAL) == 0

    # Audit: one entry per pay() on every path (failures + the deny).
    assert len(audit.entries) == BREAKER_MAX_FAILURES + 1
    failed = [e for e in audit.entries if e[2].state == "failed"]
    refused = [e for e in audit.entries if e[2].state == "refused"]
    assert len(failed) == BREAKER_MAX_FAILURES
    assert len(refused) == 1


def test_settlement_success_clears_breaker_streak_same_pair():
    """A success on the SAME (agent, counterparty) pair clears its failure streak,
    so failures that stay below the threshold between successes never trip it.

    Uses the facilitator's runtime force/clear toggle to flip one counterparty
    between fail and succeed within a single run."""
    fac = MockFacilitator()
    ep, pdp, ledger, store, audit = _stack(fac)
    m = _mandate(per_tx="10.00", total="1000.00")
    store.put(m)
    cp = "intermittent_cp"
    agent = m.subject_agent_id

    # (BREAKER_MAX_FAILURES - 1) failures: below the threshold, circuit stays closed.
    fac.force_failure(cp)
    for _ in range(BREAKER_MAX_FAILURES - 1):
        ep.pay(_intent(m, amount="1.00", counterparty=cp))
    assert ledger.breaker_is_open(agent, cp) is False

    # A success clears the streak.
    fac.clear_failure(cp)
    r_ok = ep.pay(_intent(m, amount="1.00", counterparty=cp))
    assert r_ok["verdict"] == "ALLOW" and r_ok["settlement_ref"] is not None
    assert ledger.breaker_is_open(agent, cp) is False

    # Another (BREAKER_MAX_FAILURES - 1) failures after the reset: still below
    # threshold because the streak was cleared, so the circuit never opens.
    fac.force_failure(cp)
    for _ in range(BREAKER_MAX_FAILURES - 1):
        ep.pay(_intent(m, amount="1.00", counterparty=cp))
    assert ledger.breaker_is_open(agent, cp) is False


def test_six_forced_failures_exact_outcome_sequence():
    """Regression lock for the breaker double-count bug (task #5).

    The breaker must be fed EXACTLY ONCE per failure (by core, via pdp.release).
    If the EnforcementPoint also records the outcome, each failure counts twice
    and the circuit opens after BREAKER_MAX_FAILURES/2 failures instead of
    BREAKER_MAX_FAILURES. This pins the exact outcome sequence for six
    consecutive forced-failure pays so that regression is impossible to miss.

    With BREAKER_MAX_FAILURES == 3: three real settle-failures, then the circuit
    is open and every further pay is refused at decide() (facilitator untouched).
    """
    assert BREAKER_MAX_FAILURES == 3, "this exact-sequence test assumes the default 3"
    fac = MockFacilitator(fail_counterparties=["flaky_cp"])
    ep, pdp, ledger, store, audit = _stack(fac)
    m = _mandate(per_tx="10.00", total="1000.00")
    store.put(m)

    for _ in range(6):
        ep.pay(_intent(m, amount="5.00", counterparty="flaky_cp"))

    # RecordingAudit stores (intent, decision, outcome) tuples; outcome is [2].
    sequence = [e[2].state for e in audit.entries]
    assert sequence == ["failed", "failed", "failed", "refused", "refused", "refused"]
    # The rail was attempted exactly 3 times (refused pays never settle).
    assert fac.call_count == 3
    # No budget consumed: every hold released, denied pays never reserved.
    assert ledger.consumed(m.mandate_id, "USDC", Window.TOTAL) == 0


def test_revoked_mandate_denied():
    """A revoked mandate fails closed at the PDP; rails settles nothing."""
    fac = MockFacilitator()
    ep, pdp, ledger, store, audit = _stack(fac)
    m = _mandate()
    store.put(m)
    store.revoke(m.mandate_id, "compromised")

    result = ep.pay(_intent(m))

    assert result["verdict"] == "DENY"
    assert fac.call_count == 0
    assert "revoked" in result["reason"]


def test_real_audit_chain_verifies(tmp_path):
    """Full-stack: EnforcementPoint -> real PDP/Ledger/Store -> real AuditLog,
    then the real Verifier accepts the produced chain.

    Drives all three DoD-shaped outcomes (settled / refused / failed) through one
    EnforcementPoint so the chain mixes verdicts, then checkpoints and verifies —
    proving exactly one append per pay() yields a valid hash-chain the verifier
    (with mandate-scope consistency) signs off on.
    """
    from curb.audit import AuditLog
    from curb.verifier import Verifier

    log_path = str(tmp_path / "audit.jsonl")
    ledger = Ledger()
    store = MandateStore()
    pdp = PolicyDecisionPoint(ledger, store, RecordingAudit())
    audit = AuditLog(log_path)  # the REAL hash-chained, signed log
    fac = MockFacilitator(fail_counterparties=["flaky_cp"])
    ep = EnforcementPoint(pdp, fac, audit)

    m = _mandate(per_tx="10.00", total="20.00")
    store.put(m)

    r_ok = ep.pay(_intent(m, amount="5.00", counterparty="merchant_abc"))   # settled
    r_fail = ep.pay(_intent(m, amount="5.00", counterparty="flaky_cp"))      # failed
    r_deny = ep.pay(_intent(m, amount="50.00", counterparty="merchant_abc")) # refused (per-tx)

    assert (r_ok["verdict"], r_fail["verdict"], r_deny["verdict"]) == (
        "ALLOW",
        "ALLOW",
        "DENY",
    )

    # Exactly one audit entry per pay(), in order, with the expected outcomes.
    assert [e.outcome.state for e in audit.entries] == ["settled", "failed", "refused"]

    # Sign the head, then verify the whole chain (incl. mandate-scope consistency).
    audit.checkpoint()
    ok, errors = Verifier().verify(audit, mandates=store)
    assert ok, f"verifier rejected the chain: {errors}"

    # Reloading the persisted JSONL reproduces an equally-valid chain (the hashes
    # are reproducible from disk alone — no in-memory state required).
    reloaded = AuditLog(log_path)
    ok2, errors2 = Verifier().verify(reloaded, mandates=store)
    assert ok2, f"verifier rejected the reloaded chain: {errors2}"
    assert [e.outcome.state for e in reloaded.entries] == ["settled", "failed", "refused"]
