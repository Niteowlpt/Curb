"""Scope checks — the static, non-stateful half of a policy decision.

OWNER: backend-core.

These are pure functions over (intent, scope): per-transaction ceiling,
counterparty allow/deny with fnmatch globs, rail-in-scope, and the
per-run iteration cap. The *stateful* checks (cumulative budgets, velocity,
concurrency, circuit breaker) live in the ledger; these are the checks that need
no history and can be evaluated from the intent + scope alone.

Each check returns a (ok, reason) tuple so the PDP can build a precise rule_path.
"""
from __future__ import annotations

from fnmatch import fnmatch

from curb.models import PaymentIntent, Scope


def check_rail(intent: PaymentIntent, scope: Scope) -> tuple[bool, str]:
    """The intent's rail must be one the mandate authorises."""
    if scope.rails and intent.rail not in scope.rails:
        return False, f"rail_not_in_scope:{intent.rail}"
    return True, "rail_ok"


def check_per_tx_max(intent: PaymentIntent, scope: Scope) -> tuple[bool, str]:
    """Single-transaction ceiling. Currency must match to constrain."""
    cap = scope.per_tx_max
    if cap is None:
        return True, "per_tx_max_unset"
    if cap.currency != intent.amount.currency:
        # A ceiling in another currency cannot be compared; fail closed.
        return False, f"per_tx_currency_mismatch:{intent.amount.currency}!={cap.currency}"
    if intent.amount.minor > cap.minor:
        return False, f"per_tx_max_exceeded:{intent.amount.minor}>{cap.minor}"
    return True, "per_tx_ok"


def check_counterparty(intent: PaymentIntent, scope: Scope) -> tuple[bool, str]:
    """Allow/deny the counterparty by exact id or fnmatch glob.

    * mode="allow": if the allow list is non-empty, the counterparty MUST match
      it (by exact id or glob). An EMPTY allow list means "no counterparty
      restriction" — every counterparty is permitted. This matches the frozen
      model default (`CounterpartyRule()` = allow + empty) and the test
      builders' documented semantics: a mandate that names no counterparties
      does not constrain them. To allow nothing, use mode="deny" with a "*"
      pattern.
    * mode="deny": the counterparty is rejected if it matches the deny list;
      anything else is permitted.
    """
    rule = scope.counterparties
    cid = intent.counterparty_id

    def matches(value: str) -> bool:
        if value in rule.ids:
            return True
        return any(fnmatch(value, pat) for pat in rule.patterns)

    if rule.mode == "deny":
        if matches(cid):
            return False, f"counterparty_denied:{cid}"
        return True, "counterparty_ok"

    # mode == "allow"
    if not rule.ids and not rule.patterns:
        return True, "counterparty_unrestricted"
    if matches(cid):
        return True, "counterparty_ok"
    return False, f"counterparty_not_allowed:{cid}"


def check_iteration_cap(
    intent: PaymentIntent, scope: Scope, run_iteration: int | None
) -> tuple[bool, str]:
    """Per-run iteration cap (an agentic-loop tripwire).

    `run_iteration` is the 1-based count of *this* attempt within the run, as
    tracked by the enforcement point. If the caller does not track iterations
    (None) the cap is not enforced here — the ledger's PER_RUN budget and
    velocity caps still bound the run.
    """
    cap = scope.iteration_cap_per_run
    if cap is None or run_iteration is None:
        return True, "iteration_cap_unset"
    if run_iteration > cap:
        return False, f"iteration_cap_exceeded:{run_iteration}>{cap}"
    return True, "iteration_ok"


def static_checks(
    intent: PaymentIntent, scope: Scope, run_iteration: int | None = None
) -> tuple[bool, str]:
    """Run every stateless check in order; return the first failure or (True, ...).

    Order is deliberate: rail, then per-tx ceiling, then counterparty, then the
    iteration cap. The PDP uses the returned reason as the rule_path tail.
    """
    for check in (
        check_rail(intent, scope),
        check_per_tx_max(intent, scope),
        check_counterparty(intent, scope),
        check_iteration_cap(intent, scope, run_iteration),
    ):
        ok, reason = check
        if not ok:
            return False, reason
    return True, "static_ok"
