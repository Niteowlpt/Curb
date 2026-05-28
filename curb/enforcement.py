"""Enforcement point — the boundary that drives the firewall on every payment.

This is the only thing the agent's rail client talks to. For one payment it:

  1. asks the PDP to `decide(intent)` (mandate + budget check; reserves on ALLOW);
  2. on **ALLOW** calls the mock x402 facilitator to `settle`, then tells the PDP
     to `commit(reservation, settlement_ref)` on success or `release(reservation)`
     on failure (so a failed rail call never burns budget);
  3. on **DENY** / **STEP_UP** settles nothing;
  4. writes **exactly one** audit entry per `pay()` — append-once is the rule the
     audit chain and verifier depend on.

It returns a small result dict the caller (demo/tests) can assert on.

PROD: this object would sit behind the agent's HTTP egress / MCP tool proxy and
intercept real 402 challenges; here it's a plain in-process call.
"""
from __future__ import annotations

from typing import Optional

from curb.models import Decision, Outcome, PaymentIntent, Verdict
from curb.pdp import AuditSink, PolicyDecisionPoint


class EnforcementPoint:
    def __init__(
        self,
        pdp: PolicyDecisionPoint,
        facilitator,  # MockFacilitator (duck-typed: .settle(intent) -> (ok, ref))
        audit: AuditSink,
    ) -> None:
        self.pdp = pdp
        self.facilitator = facilitator
        self.audit = audit

    def pay(self, intent: PaymentIntent) -> dict:
        """Run one payment through the firewall.

        Returns ``{"verdict", "settlement_ref", "reason"}``. Exactly one audit
        entry is appended before returning, on every path (allow/deny/failure).
        """
        decision: Decision = self.pdp.decide(intent)

        settlement_ref: Optional[str] = None

        if decision.verdict == Verdict.ALLOW:
            outcome = self._settle_and_finalize(intent, decision)
            settlement_ref = outcome.settlement_ref
        elif decision.verdict == Verdict.STEP_UP:
            # Reserved-but-awaiting-approval; MVP has no approver, so nothing
            # settles. (PDP does not currently emit STEP_UP, but be explicit.)
            outcome = Outcome(state="step_up_pending")
        else:  # DENY
            outcome = Outcome(state="refused")

        # --- the one and only audit append for this pay() call ---
        self.audit.append(intent, decision, outcome)

        return {
            "verdict": decision.verdict.value,
            "settlement_ref": settlement_ref,
            "reason": decision.reason,
        }

    # ------------------------------------------------------------------

    def _settle_and_finalize(self, intent: PaymentIntent, decision: Decision) -> Outcome:
        """ALLOW path: settle on the rail, then commit (ok) or release (fail).

        The reservation must be resolved exactly once: commit on success,
        release on failure. If the PDP ALLOWed without a reservation_id (it
        shouldn't), we still record the rail outcome but have nothing to
        commit/release.

        The retry-storm circuit breaker is fed entirely by the PDP/Ledger:
        pdp.commit() records a settlement success and pdp.release() records a
        settlement failure (resolving the (agent, counterparty) pair from the
        reservation). The enforcement point therefore does NOT touch the breaker
        directly — doing so would DOUBLE-COUNT each outcome and open the circuit
        after half as many failures. We just commit/release correctly and the
        breaker takes care of itself.
        """
        rsv = decision.reservation_id
        ok, settlement_ref = self.facilitator.settle(intent)

        if ok:
            if rsv is not None:
                self.pdp.commit(rsv, settlement_ref)
            return Outcome(state="settled", settlement_ref=settlement_ref)

        # rail failed — give the held budget back so a retry storm can't drain it
        # (this also records the failure against the breaker, inside the PDP).
        if rsv is not None:
            self.pdp.release(rsv)
        return Outcome(state="failed")
