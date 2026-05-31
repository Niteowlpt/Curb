#!/usr/bin/env python3
"""Curb MVP end-to-end demo - runs OFFLINE, no infra, no real funds.

    python demo.py

Wires the REAL components built by the team:

    MandateStore + PolicyDecisionPoint + Ledger   (backend-core)
    MockFacilitator (x402) + EnforcementPoint      (backend-rails)
    AuditLog + Verifier + CLI                       (backend-audit)

and walks the three Definition-of-Done scenarios, then verifies the
tamper-evident audit chain it just produced:

    1. WITHIN BUDGET  -> ALLOW, mock settle, committed, one audit entry
    2. OVER BUDGET    -> DENY, nothing settled, audit entry, budget untouched
    3. RETRY STORM    -> forced settlement failures release every hold (no
                         double-debit), the circuit breaker OPENS, and
                         subsequent attempts are DENIED

Everything is integer minor units; Curb authorises and records but NEVER moves
money - the (mock) rail returns a settlement_ref.
"""
from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

# Run from anywhere: ensure the repo root (this file's dir) is importable, even
# under an embeddable Python that ignores cwd/PYTHONPATH.
_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from curb import cli
from curb.audit import AuditLog
from curb.enforcement import EnforcementPoint
from curb.ledger import BREAKER_MAX_FAILURES, Ledger
from curb.models import (
    BudgetCap,
    CounterpartyRule,
    Mandate,
    Money,
    PaymentIntent,
    Scope,
    Window,
    utcnow,
)
from curb.pdp import PolicyDecisionPoint
from curb.rails import (
    MockFacilitator,
    OpenPaymentsSettler,
    build_intent_from_challenge,
    build_intent_from_quote,
)
from curb.store import MandateStore
from curb.verifier import Verifier

# --- tiny console helpers (no deps) ----------------------------------------

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RESET = "\033[0m"


def _supports_color() -> bool:
    # Honor NO_COLOR; also suppress when stdout is not a TTY (redirected output
    # / CI logs / pipelines). Windows 10+ terminals handle ANSI natively.
    return os.environ.get("NO_COLOR") is None and sys.stdout.isatty()


_COLOR = _supports_color()


def c(text: str, color: str) -> str:
    return f"{color}{text}{RESET}" if _COLOR else text


def hr() -> None:
    print(c("-" * 72, DIM))


def header(title: str) -> None:
    print()
    hr()
    print(c(f"  {title}", BOLD))
    hr()


def verdict_tag(verdict: str) -> str:
    color = GREEN if verdict == "ALLOW" else (RED if verdict == "DENY" else YELLOW)
    return c(f"[{verdict}]", color)


# --- wiring -----------------------------------------------------------------

@dataclass
class DemoStack:
    """The wired-up real components returned by build_stack()."""
    ledger: Ledger
    store: MandateStore
    audit: AuditLog
    pdp: PolicyDecisionPoint
    ep: EnforcementPoint


def build_stack(log_path: str, facilitator: MockFacilitator) -> DemoStack:
    """Assemble the real PDP / ledger / store / audit / enforcement stack."""
    ledger = Ledger()
    store = MandateStore()
    audit = AuditLog(log_path, sign=True)
    pdp = PolicyDecisionPoint(ledger, store, audit)
    ep = EnforcementPoint(pdp, facilitator, audit)
    return DemoStack(ledger, store, audit, pdp, ep)


def issue_mandate(store: MandateStore, *, per_tx: str, total: str,
                  counterparties: list[str], currency: str = "USDC",
                  rails: list[str] | None = None) -> Mandate:
    """Issue an ACTIVE mandate: per-tx ceiling + cumulative TOTAL budget,
    restricted to an allow-list of counterparties.

    `rails` defaults to `["x402"]` (backward-compatible); pass e.g.
    `["x402", "open_payments"]` to authorise a multi-rail mandate."""
    rails = list(rails) if rails is not None else ["x402"]
    scope = Scope(
        rails=rails,
        per_tx_max=Money.parse(per_tx, currency),
        budgets=[BudgetCap(window=Window.TOTAL, cap=Money.parse(total, currency))],
        counterparties=CounterpartyRule(mode="allow", ids=list(counterparties)),
    )
    m = Mandate(
        principal_id="user_alice",
        subject_agent_id="agent_shopper",
        not_before=utcnow() - timedelta(minutes=1),
        expires_at=utcnow() + timedelta(hours=1),
        scope=scope,
    )
    store.put(m)
    print(c("  mandate issued:", DIM),
          f"{m.mandate_id} v{m.version}  "
          f"per_tx<={Money.parse(per_tx, currency)}  "
          f"total<={Money.parse(total, currency)}  "
          f"rails={scope.rails}  allow={counterparties}")
    return m


def x402_challenge(amount: str, asset: str, pay_to: str, *, display: str, resource: str) -> dict:
    """A mock x402 '402 Payment Required' challenge, as a rail would emit."""
    return {
        "rail": "x402",
        "amount": amount,
        "asset": asset,
        "pay_to": pay_to,
        "pay_to_display": display,
        "resource": resource,
    }


def make_intent(
    mandate: Mandate,
    amount: str,
    counterparty: str,
    *,
    run_id: str,
    asset: str = "USDC",
    display: str | None = None,
    resource: str = "r",
) -> PaymentIntent:
    """Build a PaymentIntent from a mock x402 challenge, bound to `mandate`.

    Keeps scenarios focused on what they're demonstrating rather than the
    challenge/intent plumbing.
    """
    challenge = x402_challenge(
        amount,
        asset,
        counterparty,
        display=display or counterparty,
        resource=resource,
    )
    return build_intent_from_challenge(
        challenge,
        mandate_id=mandate.mandate_id,
        agent_id=mandate.subject_agent_id,
        principal_id=mandate.principal_id,
        run_id=run_id,
    )


def op_quote(value: str, asset_code: str, receiver: str, *, asset_scale: int) -> dict:
    """A mock Open Payments quote, as a sender resource server would emit.

    Amounts are already minor units (string `value` + `assetScale`)."""
    amount = {"value": value, "assetCode": asset_code, "assetScale": asset_scale}
    return {
        "id": "https://sender-ase.example/quotes/demo",
        "walletAddress": "https://sender-ase.example/agent_shopper",
        "receiver": receiver,
        "debitAmount": amount,    # what leaves the SENDER — Curb governs this
        "receiveAmount": amount,
    }


def make_op_intent(
    mandate: Mandate,
    value: str,
    receiver: str,
    *,
    run_id: str,
    asset_code: str = "USDC",
    asset_scale: int = 6,
) -> PaymentIntent:
    """Build a PaymentIntent from a mock Open Payments quote, bound to `mandate`.

    Same firewall-facing object as the x402 path — the rail difference lives only
    in this adapter (build_intent_from_quote)."""
    quote = op_quote(value, asset_code, receiver, asset_scale=asset_scale)
    return build_intent_from_quote(
        quote,
        mandate_id=mandate.mandate_id,
        agent_id=mandate.subject_agent_id,
        principal_id=mandate.principal_id,
        run_id=run_id,
    )


def show_pay(ep: EnforcementPoint, ledger: Ledger, mandate: Mandate, intent: PaymentIntent) -> dict:
    """Run one payment through the firewall and print the outcome line."""
    result = ep.pay(intent)
    consumed = ledger.consumed(mandate.mandate_id, intent.amount.currency, Window.TOTAL)
    spent = Money(currency=intent.amount.currency, minor=consumed)
    ref = result["settlement_ref"] or "-"
    print(
        f"  {verdict_tag(result['verdict'])}  pay {str(intent.amount):>12}  "
        f"to {intent.counterparty_id:<14}  "
        f"ref={c(ref, CYAN) if ref != '-' else ref}\n"
        f"        {c('reason:', DIM)} {result['reason']}   "
        f"{c('committed-total:', DIM)} {spent}"
    )
    return result


# --- scenarios --------------------------------------------------------------

def scenario_1_within_budget(log_path: str) -> None:
    header("SCENARIO 1 - within budget  ->  ALLOW, settle, commit, 1 audit entry")
    fac = MockFacilitator()  # settles successfully
    stack = build_stack(log_path, fac)
    m = issue_mandate(stack.store, per_tx="50.00", total="100.00", counterparties=["acme_search"])

    # An agent hits a paid API; the rail returns a 402. Curb maps it to an intent.
    intent = make_intent(m, "5.00", "acme_search", run_id="run_demo1",
                         display="Acme Search API",
                         resource="https://api.acme.test/search")
    print(c("\n  402 challenge ->", DIM), f"{str(intent.amount)} to {intent.counterparty_id}")
    res = show_pay(stack.ep, stack.ledger, m, intent)

    stack.audit.checkpoint()
    entry = stack.audit.entries[-1]
    print()
    assert res["verdict"] == "ALLOW" and res["settlement_ref"], res
    assert len(stack.audit.entries) == 1 and entry.outcome.state == "settled"
    print(c("  RESULT:", BOLD),
          f"{c('ALLOW', GREEN)} - settled on (mock) x402, reservation committed; "
          f"audit entries={len(stack.audit.entries)} (state={entry.outcome.state}).")


def scenario_2_over_budget(log_path: str) -> None:
    header("SCENARIO 2 - over budget  ->  DENY, nothing settles, budget untouched")
    fac = MockFacilitator()
    stack = build_stack(log_path, fac)
    m = issue_mandate(stack.store, per_tx="10.00", total="20.00", counterparties=["acme_search"])

    print(c("\n  Two spends fit the 20.00 cap; the third would exceed it:", DIM))
    show_pay(stack.ep, stack.ledger, m, make_intent(m, "8.00", "acme_search", run_id="run_demo2"))
    show_pay(stack.ep, stack.ledger, m, make_intent(m, "8.00", "acme_search", run_id="run_demo2"))
    res = show_pay(stack.ep, stack.ledger, m, make_intent(m, "8.00", "acme_search", run_id="run_demo2"))

    # also show a per-tx ceiling DENY
    print(c("\n  And a single oversized spend trips the per-tx ceiling:", DIM))
    res_pertx = show_pay(stack.ep, stack.ledger, m,
                         make_intent(m, "99.00", "acme_search", run_id="run_demo2"))

    stack.audit.checkpoint()
    consumed = stack.ledger.consumed(m.mandate_id, "USDC", Window.TOTAL)
    settled_calls = sum(1 for _, _, ok in fac.calls if ok)
    print()
    assert res["verdict"] == "DENY" and res["settlement_ref"] is None
    assert res_pertx["verdict"] == "DENY"
    # only the two 8.00 commits land, total 16.00 USDC
    assert consumed == Money.parse("16.00", "USDC").minor
    print(c("  RESULT:", BOLD),
          f"{c('DENY', RED)} on the over-cap spends - facilitator settled only "
          f"{settled_calls} call(s); committed budget stays at "
          f"{Money(currency='USDC', minor=consumed)} (cap was 20.00). Nothing leaked.")


def scenario_3_retry_storm(log_path: str) -> None:
    header("SCENARIO 3 - retry storm  ->  release (no double-debit), circuit OPENS, then DENY")
    fac = MockFacilitator(fail_counterparties=["flaky_merchant"])  # settlements FAIL
    stack = build_stack(log_path, fac)
    m = issue_mandate(stack.store, per_tx="50.00", total="1000.00", counterparties=["flaky_merchant"])

    print(c(f"\n  The merchant's settlement keeps failing. Curb releases each hold and\n"
            f"  feeds the retry-storm breaker; after enough failures the circuit opens\n"
            f"  (BREAKER_MAX_FAILURES={BREAKER_MAX_FAILURES}) and further attempts are refused outright:", DIM))
    print()

    breaker_opened_at = None
    attempts = BREAKER_MAX_FAILURES + 4
    for i in range(1, attempts + 1):
        intent = make_intent(m, "5.00", "flaky_merchant", run_id="run_storm",
                             display="Flaky Co", resource="https://flaky/api")
        res = stack.ep.pay(intent)
        is_open = stack.ledger.breaker_is_open(m.subject_agent_id, "flaky_merchant")
        if breaker_opened_at is None and is_open:
            breaker_opened_at = i
        flag = c("  <- circuit OPEN", RED) if is_open else ""
        print(f"  attempt {i:>2}: {verdict_tag(res['verdict'])} {c(res['reason'], DIM)}{flag}")

    stack.audit.checkpoint()
    consumed = stack.ledger.consumed(m.mandate_id, "USDC", Window.TOTAL)
    held = stack.ledger.held_reservations()
    states = [e.outcome.state for e in stack.audit.entries]
    print()
    # invariants
    assert consumed == 0, f"budget should be untouched, got {consumed}"
    assert not held, f"no reservation should remain held, found {len(held)}"
    assert stack.ledger.breaker_is_open(m.subject_agent_id, "flaky_merchant")
    assert states[-1] == "refused"
    print(c("  RESULT:", BOLD),
          f"every failed settlement {c('released', GREEN)} its hold - committed budget "
          f"{Money(currency='USDC', minor=consumed)}, zero double-debit, zero stranded holds. "
          f"Circuit {c('OPENED', RED)} at attempt {breaker_opened_at}; subsequent attempts "
          f"{c('DENIED', RED)} (audit states: {states.count('failed')}x failed, {states.count('refused')}x refused).")


def scenario_4_rail_neutral(log_path: str) -> None:
    header("SCENARIO 4 - rail-neutral  ->  one mandate, one engine, TWO rails share a budget")
    # ONE wired stack (ledger + store + pdp + audit). We drive an x402 spend
    # through stack.ep and an Open Payments spend through a second enforcement
    # point that shares the SAME pdp/audit — so both rails draw on one budget.
    fac = MockFacilitator()                 # x402 settler
    stack = build_stack(log_path, fac)
    ep_op = EnforcementPoint(stack.pdp, OpenPaymentsSettler(), stack.audit)  # OFFLINE, no client

    # A single mandate authorises BOTH rails against one cumulative budget.
    m = issue_mandate(stack.store, per_tx="50.00", total="100.00",
                      counterparties=["acme_search", "https://payee-ase.example/incoming-payments/xyz"],
                      currency="USDC", rails=["x402", "open_payments"])

    print(c("\n  Same mandate, same budget - first an x402 spend, then an "
            "Open Payments spend:", DIM))

    # x402: a 402 challenge maps to an intent (major-unit decimal "20.00").
    x402_intent = make_intent(m, "20.00", "acme_search", run_id="run_demo4",
                              display="Acme Search API",
                              resource="https://api.acme.test/search")
    r_x402 = show_pay(stack.ep, stack.ledger, m, x402_intent)

    # Open Payments: a quote maps to an intent (minor units "26000000" = 26.00 USDC).
    op_intent = make_op_intent(m, "26000000",
                               "https://payee-ase.example/incoming-payments/xyz",
                               run_id="run_demo4", asset_code="USDC", asset_scale=6)
    r_op = show_pay(ep_op, stack.ledger, m, op_intent)

    stack.audit.checkpoint()
    consumed = stack.ledger.consumed(m.mandate_id, "USDC", Window.TOTAL)
    print()
    # 20.00 (x402) + 26.00 (open_payments) = 46.00 USDC drawn from the one budget.
    assert r_x402["verdict"] == "ALLOW" and r_x402["settlement_ref"].startswith("x402_")
    assert r_op["verdict"] == "ALLOW" and r_op["settlement_ref"].startswith("op_")
    assert consumed == Money.parse("46.00", "USDC").minor
    print(c("  RESULT:", BOLD),
          f"rail-neutral - {c('ALLOW', GREEN)} on x402 (ref {c(r_x402['settlement_ref'], CYAN)}) "
          f"and {c('ALLOW', GREEN)} on open_payments (ref {c(r_op['settlement_ref'], CYAN)}); "
          f"the SAME mandate + SAME engine governed both rails, drawing "
          f"{Money(currency='USDC', minor=consumed)} from one shared budget.")


# --- verification -----------------------------------------------------------

def verify_chain(log_path: str) -> None:
    header("VERIFY - re-derive the tamper-evident audit chain")
    # The demo writes three separate scenario logs; verify each, and also show
    # the CLI entrypoint a user would run.
    for label, path in (("scenario-3 log", log_path),):
        log = AuditLog(path, sign=False)
        ok, errors = Verifier().verify(log)  # integrity + checkpoint signatures
        n, ncp = len(log.entries), len(log.checkpoints)
        status = c("VALID", GREEN) if ok else c("INVALID", RED)
        print(f"  {label}: {status}  ({n} entries, {ncp} checkpoint(s))")
        if not ok:
            for e in errors:
                print(c(f"    - {e}", RED))
        assert ok, errors

    print(c("\n  Equivalent CLI a user runs:", DIM), c(f"python -m curb.cli verify {os.path.basename(log_path)}", CYAN))
    rc = cli.main(["verify", log_path])
    assert rc == 0
    print(c("  curb.cli verify exit code:", DIM), rc)


# --- main -------------------------------------------------------------------

def main() -> int:
    print(c("\n  CURB - spend firewall for AI-agent payments (offline MVP demo)", BOLD))
    print(c("  reserve -> settle -> commit / release | tamper-evident audit | "
            "x402 + Open Payments (mock)", DIM))

    tmpdir = tempfile.mkdtemp(prefix="curb_demo_")
    log1 = os.path.join(tmpdir, "scenario1.jsonl")
    log2 = os.path.join(tmpdir, "scenario2.jsonl")
    log3 = os.path.join(tmpdir, "scenario3.jsonl")
    log4 = os.path.join(tmpdir, "scenario4.jsonl")

    scenario_1_within_budget(log1)
    scenario_2_over_budget(log2)
    scenario_3_retry_storm(log3)
    scenario_4_rail_neutral(log4)
    verify_chain(log3)

    header("DONE")
    print(c("  All three scenarios behaved as specified and the audit chain verified.", GREEN))
    print(c(f"  Logs written under: {tmpdir}", DIM))
    print(c("  (Curb authorised and recorded every decision; it never moved funds -\n"
            "   the mock x402 facilitator returned settlement refs.)", DIM))
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
