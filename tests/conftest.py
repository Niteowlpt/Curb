"""Shared pytest fixtures + builders for the Curb test suite.

Everything here depends ONLY on `curb.models` (the frozen contract) so it is
safe to author before the other modules land. Module-specific fixtures import
their targets lazily inside the fixture body, so collection never fails just
because a sibling module is still a stub.
"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

# --- make `import curb` work no matter how pytest is invoked ----------------
# The repo root is the parent of this tests/ dir. Some interpreters here are
# embeddable builds that ignore PYTHONPATH, so we insert it explicitly.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from curb.models import (  # noqa: E402  (after sys.path patch)
    BudgetCap,
    CounterpartyRule,
    Mandate,
    MandateStatus,
    Money,
    PaymentIntent,
    Scope,
    Window,
    utcnow,
)


# --- money helpers ----------------------------------------------------------

def eur(amount: str | int) -> Money:
    """EUR Money from a major-unit amount, e.g. eur('5.00') or eur(5)."""
    return Money.parse(str(amount), "EUR")


# --- mandate / scope builders ----------------------------------------------

def make_scope(
    *,
    per_tx_max: Money | None = None,
    total_cap: Money | None = None,
    per_day_cap: Money | None = None,
    per_run_cap: Money | None = None,
    rails: list[str] | None = None,
    velocity_max_count: int | None = None,
    velocity_window_seconds: int = 3600,
    concurrency_max: int | None = None,
    iteration_cap_per_run: int | None = None,
    cp_mode: str = "allow",
    cp_ids: list[str] | None = None,
    cp_patterns: list[str] | None = None,
) -> Scope:
    """Build a Scope. Counterparties default to an empty allow-rule, which
    (per the contract) is the permissive case unless ids/patterns are set."""
    budgets: list[BudgetCap] = []
    if total_cap is not None:
        budgets.append(BudgetCap(window=Window.TOTAL, cap=total_cap))
    if per_day_cap is not None:
        budgets.append(BudgetCap(window=Window.PER_DAY, cap=per_day_cap))
    if per_run_cap is not None:
        budgets.append(BudgetCap(window=Window.PER_RUN, cap=per_run_cap))
    return Scope(
        rails=rails if rails is not None else ["x402"],
        per_tx_max=per_tx_max,
        budgets=budgets,
        velocity_max_count=velocity_max_count,
        velocity_window_seconds=velocity_window_seconds,
        concurrency_max=concurrency_max,
        iteration_cap_per_run=iteration_cap_per_run,
        counterparties=CounterpartyRule(
            mode=cp_mode,
            ids=cp_ids or [],
            patterns=cp_patterns or [],
        ),
    )


def make_mandate(
    *,
    scope: Scope | None = None,
    principal_id: str = "principal_acme",
    subject_agent_id: str = "agent_buyer",
    status: MandateStatus = MandateStatus.ACTIVE,
    not_before_delta_s: int = -60,
    expires_delta_s: int = 3600,
    parents: list[str] | None = None,
    version: int = 1,
) -> Mandate:
    """Build a Mandate with sane defaults: active, valid-now, expires in 1h.

    `not_before_delta_s` / `expires_delta_s` are offsets from now so tests can
    cheaply make expired / not-yet-valid mandates.
    """
    now = utcnow()
    return Mandate(
        version=version,
        principal_id=principal_id,
        subject_agent_id=subject_agent_id,
        not_before=now + timedelta(seconds=not_before_delta_s),
        expires_at=now + timedelta(seconds=expires_delta_s),
        status=status,
        scope=scope if scope is not None else make_scope(per_tx_max=eur("100.00")),
        parents=parents or [],
    )


def make_intent(
    mandate: Mandate,
    *,
    amount: Money | None = None,
    counterparty_id: str = "merchant_api_co",
    counterparty_display: str | None = None,
    rail: str = "x402",
    resource: str | None = "https://api.example.com/tool",
    run_id: str | None = "run_1",
    session_id: str | None = "sess_1",
) -> PaymentIntent:
    """Build a PaymentIntent that cites `mandate` (id + version wired through)."""
    return PaymentIntent(
        agent_id=mandate.subject_agent_id,
        principal_id=mandate.principal_id,
        mandate_id=mandate.mandate_id,
        mandate_version=mandate.version,
        rail=rail,
        amount=amount if amount is not None else eur("5.00"),
        counterparty_id=counterparty_id,
        counterparty_display=counterparty_display,
        resource=resource,
        run_id=run_id,
        session_id=session_id,
    )


# --- fixtures: expose the builders + a tmp working area ---------------------

@pytest.fixture
def mk_scope():
    return make_scope


@pytest.fixture
def mk_mandate():
    return make_mandate


@pytest.fixture
def mk_intent():
    return make_intent


@pytest.fixture
def eur_money():
    return eur


@pytest.fixture
def tmp_log(tmp_path) -> Path:
    """A path for a fresh audit log file inside pytest's tmp dir."""
    return tmp_path / "audit_log.jsonl"
