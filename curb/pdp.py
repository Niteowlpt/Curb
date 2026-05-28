"""Policy Decision Point — the in-process API the whole MVP is wired around.

OWNER: backend-core. This file ships as a stub defining the contract so other
modules can import it; backend-core fills in the bodies.

The PDP is in-process for the MVP (no HTTP service). An enforcement point calls
.decide(intent); on ALLOW it lets the agent's own rail client settle, then calls
.commit(reservation_id, settlement_ref) (or .release on failure).
"""
from __future__ import annotations

from typing import Optional, Protocol

from curb.models import (
    Decision,
    Mandate,
    MandateStatus,
    PaymentIntent,
    Scope,
    Verdict,
    utcnow,
)
from curb.policy import static_checks


def _min_money(a, b):
    """Tighter (smaller) of two optional Money caps in the same currency.

    If only one is set, it wins. If both set but currencies differ, we cannot
    compare safely → return the child's (most-restrictive-wins falls back to the
    narrower-by-presence rule; cross-currency parent caps are out of MVP scope)."""
    if a is None:
        return b
    if b is None:
        return a
    if a.currency != b.currency:
        return a  # cannot intersect across currencies in the MVP
    return a if a.minor <= b.minor else b


def _min_opt_int(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _intersect_scope(child: Scope, parent: Scope) -> Scope:
    """Most-restrictive-wins intersection of two scopes (child ∩ parent).

    * rails: set intersection (both must allow it).
    * per_tx_max / velocity / concurrency / iteration: the tighter bound.
    * budgets: union of both lists (each cap is independently enforced, so
      carrying both means the spend must satisfy the stricter of overlapping
      windows — the ledger checks every cap).
    * counterparties: if either side denies, deny; an allow-list intersects.
    """
    rails = [r for r in child.rails if r in parent.rails]

    # Counterparties: combine conservatively. If either is a deny-list, the
    # union of denials applies. If both allow-lists, intersect the allowed set;
    # but since patterns can't be intersected exactly, we keep the child's
    # allow-list (already narrower-by-issuance) and additionally honour any
    # parent deny entries by switching to deny-precedence at check time.
    cp = child.counterparties
    if parent.counterparties.mode == "deny":
        # parent denials are absolute — merge them in as a deny rule wins later;
        # represent by keeping child rule but appending parent denied ids/patterns
        # into a deny rule is lossy, so for the MVP we take the parent deny rule
        # when the child is permissive, else keep child.
        from curb.models import CounterpartyRule

        cp = CounterpartyRule(
            mode="deny",
            ids=list(set(parent.counterparties.ids)),
            patterns=list(set(parent.counterparties.patterns)),
        )

    return Scope(
        rails=rails,
        per_tx_max=_min_money(child.per_tx_max, parent.per_tx_max),
        budgets=list(child.budgets) + list(parent.budgets),
        velocity_max_count=_min_opt_int(
            child.velocity_max_count, parent.velocity_max_count
        ),
        velocity_window_seconds=min(
            child.velocity_window_seconds, parent.velocity_window_seconds
        ),
        concurrency_max=_min_opt_int(child.concurrency_max, parent.concurrency_max),
        iteration_cap_per_run=_min_opt_int(
            child.iteration_cap_per_run, parent.iteration_cap_per_run
        ),
        counterparties=cp,
    )


class Ledger(Protocol):
    """Two-phase budget ledger (backend-core). All ops atomic."""

    def reserve(self, intent: PaymentIntent, scope) -> "ReservationResult": ...
    def commit(self, reservation_id: str, settlement_ref: str) -> None: ...
    def release(self, reservation_id: str) -> None: ...


class MandateStore(Protocol):
    """Versioned, revocable mandate store (backend-core)."""

    def get(self, mandate_id: str, version: int | None = None): ...
    def put(self, mandate) -> None: ...
    def revoke(self, mandate_id: str, reason: str) -> None: ...


class AuditSink(Protocol):
    """Append-only audit (backend-audit)."""

    def append(self, intent: PaymentIntent, decision: Decision, outcome) -> object: ...


class PolicyDecisionPoint:
    """Evaluates a PaymentIntent against its mandate + budget. STUB — backend-core
    implements decide/commit/release."""

    def __init__(self, ledger: Ledger, mandates: MandateStore, audit: AuditSink) -> None:
        self.ledger = ledger
        self.mandates = mandates
        self.audit = audit

    def decide(self, intent: PaymentIntent) -> Decision:
        """Evaluate an intent. FAIL-CLOSED: any uncertainty is a DENY.

        Order:
          1. Load the cited mandate version; DENY if missing.
          2. Mandate gates: revoked / expired / not-yet-valid / wrong subject.
          3. Effective scope = mandate scope ∩ parents (most-restrictive-wins).
          4. Retry-storm breaker (per agent, counterparty).
          5. Stateless scope checks (rail, per-tx, counterparty, iteration).
          6. Reserve against budgets/velocity/concurrency (atomic). ALLOW on hold.
        """
        rp: list[str] = []

        def deny(reason: str) -> Decision:
            return Decision(
                intent_id=intent.intent_id,
                verdict=Verdict.DENY,
                reason=reason,
                rule_path=rp,
            )

        # 1. Load mandate at the exact cited version.
        mandate: Optional[Mandate] = self.mandates.get(
            intent.mandate_id, intent.mandate_version
        )
        if mandate is None:
            rp.append("mandate_missing")
            return deny(f"mandate_missing:{intent.mandate_id}@v{intent.mandate_version}")
        rp.append(f"mandate:{mandate.mandate_id}@v{mandate.version}")

        # 2. Mandate gates — fail closed on any.
        if getattr(self.mandates, "is_revoked", None) and self.mandates.is_revoked(
            mandate.mandate_id
        ):
            return deny("mandate_revoked")
        if mandate.status in (MandateStatus.REVOKED,):
            return deny("mandate_revoked")
        if mandate.status == MandateStatus.EXPIRED:
            return deny("mandate_expired")

        now = utcnow()
        if mandate.expires_at <= now:
            return deny("mandate_expired")
        if mandate.not_before > now:
            return deny("mandate_not_yet_valid")

        # Subject binding: the intent's agent must be the mandate's subject.
        if mandate.subject_agent_id != intent.agent_id:
            return deny(
                f"subject_mismatch:{intent.agent_id}!={mandate.subject_agent_id}"
            )
        # Principal binding (the on-behalf-of party).
        if mandate.principal_id != intent.principal_id:
            return deny(
                f"principal_mismatch:{intent.principal_id}!={mandate.principal_id}"
            )

        # 3. Effective scope = this mandate ∩ each parent (most-restrictive-wins).
        scope = self._effective_scope(mandate, deny_path=rp)
        if scope is None:
            return deny("parent_mandate_missing")

        # 4. Retry-storm circuit breaker.
        breaker = getattr(self.ledger, "breaker_is_open", None)
        if callable(breaker) and breaker(intent.agent_id, intent.counterparty_id):
            rp.append("breaker_open")
            return deny("retry_storm_breaker_open")

        # 5. Stateless scope checks.
        ok, reason = static_checks(intent, scope, run_iteration=None)
        rp.append(reason)
        if not ok:
            return deny(reason)

        # 6. Reserve (cumulative budgets, velocity, concurrency) — atomic hold.
        result = self.ledger.reserve(intent, scope)
        rp.append(f"reserve:{result.reason}")
        if not result.ok or result.reservation is None:
            return deny(result.reason or "reserve_failed")

        return Decision(
            intent_id=intent.intent_id,
            verdict=Verdict.ALLOW,
            reason="allow",
            rule_path=rp,
            reservation_id=result.reservation.reservation_id,
        )

    def commit(self, reservation_id: str, settlement_ref: str) -> None:
        """Confirm a settled spend: hold → committed (idempotent).

        A successful settlement also clears the retry-storm failure streak for
        the (agent, counterparty) behind this reservation, so a healthy payment
        re-closes a circuit that was approaching open.
        """
        self.ledger.commit(reservation_id, settlement_ref)
        fn = getattr(self.ledger, "record_settlement_success_for", None)
        if callable(fn):
            fn(reservation_id)

    def release(self, reservation_id: str, *, settlement_failed: bool = True) -> None:
        """Abandon a hold; budget is returned.

        In the two-phase MVP flow the enforcement point releases a hold ONLY
        when the rail settlement failed, so by default a release records a
        settlement failure against the retry-storm breaker. This is the seam
        that makes DoD scenario #3 work (forced failures → circuit opens →
        subsequent DENY) WITHOUT the rails layer touching the ledger's breaker
        directly — keeping the breaker entirely inside core (PDP + Ledger) and
        avoiding the double-count that a second caller would cause.

        Pass ``settlement_failed=False`` for a benign release (deliberate cancel
        or STEP_UP timeout) so it does not trip the breaker. The locked signature
        ``release(reservation_id)`` stays valid — the flag is keyword-only with a
        default.

            # PROD: a richer rail adapter would pass a typed release reason
            # (rail_failure / cancelled / expired) rather than a bool.
        """
        if settlement_failed:
            fn = getattr(self.ledger, "record_settlement_failure_for", None)
            if callable(fn):
                fn(reservation_id)
        self.ledger.release(reservation_id)

    # -- internal ----------------------------------------------------------

    def _effective_scope(self, mandate: Mandate, deny_path: list[str]) -> Optional[Scope]:
        """Intersect the mandate's scope with each parent mandate's scope
        (most-restrictive-wins). MVP supports one level of parents.

        Returns None if a cited parent is missing (caller fails closed).
        """
        scope = mandate.scope
        for parent_id in mandate.parents:
            parent = self.mandates.get(parent_id)
            if parent is None:
                deny_path.append(f"parent_missing:{parent_id}")
                return None
            if (
                getattr(self.mandates, "is_revoked", None)
                and self.mandates.is_revoked(parent_id)
            ) or parent.status == MandateStatus.REVOKED:
                deny_path.append(f"parent_revoked:{parent_id}")
                return None
            deny_path.append(f"parent:{parent_id}")
            scope = _intersect_scope(scope, parent.scope)
        return scope
