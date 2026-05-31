#!/usr/bin/env python3
"""Curb x Open Payments - LIVE test-network demo (Interledger test wallet).

Node drives the Open Payments / GNAP wire protocol (examples/openpayments-live/
op-helper.mjs, using @interledger/open-payments); Curb (this process) makes the
in-path ALLOW / DENY decision against a bounded mandate and owns the tamper-evident
audit. Curb NEVER holds funds and NEVER lets the outgoing payment be created unless
it ALLOWed it -- that is the whole point.

Two scenarios:

  DENY  (always runs; no funds, no consent): fetch a REAL quote from the test
        network, then refuse it against a mandate whose per-tx cap is lower than the
        quote -> Curb DENY, the settler is never called, no outgoing payment exists.
        This is the in-path-enforcement-above-the-GNAP-grant proof.

  ALLOW (only if OP_LIVE_SETTLE=1; needs play money + a one-time browser approval):
        a small quote within budget -> Curb ALLOW -> the settler drives the
        interactive GNAP grant (you approve in your browser) and creates a REAL
        outgoing payment; its URL becomes the settlement_ref, recorded in the audit.

Env: OP_WALLET_ADDRESS, OP_KEY_ID, OP_PRIVATE_KEY_PATH, OP_RECEIVER_WALLET_ADDRESS
     (optional) OP_LIVE_SETTLE=1
Run with Node on PATH and the SDK installed (examples/openpayments-live/).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from curb.audit import AuditLog
from curb.enforcement import EnforcementPoint
from curb.ledger import Ledger
from curb.models import (
    BudgetCap,
    CounterpartyRule,
    Mandate,
    Money,
    Scope,
    Window,
    utcnow,
)
from curb.pdp import PolicyDecisionPoint
from curb.rails import OpenPaymentsSettler, build_intent_from_quote
from curb.store import MandateStore
from curb.verifier import Verifier

_HELPER = str(Path(__file__).resolve().parent / "openpayments-live" / "op-helper.mjs")
_REQUIRED = ("OP_WALLET_ADDRESS", "OP_KEY_ID", "OP_PRIVATE_KEY_PATH", "OP_RECEIVER_WALLET_ADDRESS")


def _node(cmd: str, extra_env: dict | None = None) -> dict:
    """Run a subcommand of the Node Open Payments helper; return its JSON result.

    stderr (incl. the consent URL) is streamed through; stdout is one JSON line.
    """
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        ["node", _HELPER, cmd],
        capture_output=True,
        text=True,
        env=env,
    )
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    if proc.returncode != 0:
        raise RuntimeError(f"op-helper {cmd} failed (rc={proc.returncode})")
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError(f"op-helper {cmd} produced no JSON output")
    return json.loads(lines[-1])


class NodeOpClient:
    """Curb settler client backed by the Node helper. Remembers the last quote so
    create_outgoing_payment can reference its quoteId + debitAmount."""

    def __init__(self) -> None:
        self.last_quote: dict | None = None

    def get_quote(self, debit_value_minor: int) -> dict:
        res = _node("quote", {"OP_DEBIT_VALUE": str(debit_value_minor)})
        self.last_quote = res["quote"]
        return self.last_quote

    def create_outgoing_payment(self, intent) -> dict:
        # The settled ALLOW path is interactive (browser consent) and cannot run in a
        # single non-interactive process, so it lives in the two-step flow:
        #   1. node op-helper.mjs prepare   (returns the consent URL + continuation)
        #   2. openpayments_live_settle.py  (after you approve)
        raise NotImplementedError(
            "live settlement is two-step: run `node op-helper.mjs prepare`, approve the "
            "consent URL, then run examples/openpayments_live_settle.py"
        )


def _quote_dict(q: dict) -> dict:
    """op-helper quote -> the shape build_intent_from_quote expects."""
    return {
        "id": q["id"],
        "receiver": q["receiver"],
        "debitAmount": q["debitAmount"],
        "receiveAmount": q.get("receiveAmount"),
    }


def _stack(settler, log_path: str):
    ledger = Ledger()
    store = MandateStore()
    audit = AuditLog(log_path, sign=True)
    pdp = PolicyDecisionPoint(ledger, store, audit)
    ep = EnforcementPoint(pdp, settler, audit)
    return ep, pdp, ledger, store, audit


def _mandate(*, per_tx: str, total: str) -> Mandate:
    scope = Scope(
        rails=["open_payments"],
        per_tx_max=Money.parse(per_tx, "EUR"),
        budgets=[BudgetCap(window=Window.TOTAL, cap=Money.parse(total, "EUR"))],
        counterparties=CounterpartyRule(mode="allow", patterns=["*"]),
    )
    return Mandate(
        principal_id="user_curtis",
        subject_agent_id="agent_demo",
        not_before=utcnow() - timedelta(minutes=1),
        expires_at=utcnow() + timedelta(hours=1),
        scope=scope,
    )


def scenario_deny(tmpdir: str) -> None:
    print("\n" + "-" * 72)
    print("  LIVE DENY  ->  real Open Payments quote, Curb refuses IN-PATH (no payment)")
    print("-" * 72)
    client = NodeOpClient()
    quote = client.get_quote(500)  # 5.00 EUR debit
    print(f"  quote: id={quote['id']}")
    print(f"         debitAmount={quote['debitAmount']}  receiveAmount={quote.get('receiveAmount')}")

    settler = OpenPaymentsSettler(client=client)
    ep, pdp, ledger, store, audit = _stack(settler, os.path.join(tmpdir, "deny.jsonl"))
    m = _mandate(per_tx="1.00", total="100.00")  # 1.00 cap < 5.00 quote
    store.put(m)

    intent = build_intent_from_quote(
        _quote_dict(quote),
        mandate_id=m.mandate_id,
        agent_id=m.subject_agent_id,
        principal_id=m.principal_id,
        run_id="live_deny",
    )
    res = ep.pay(intent)
    print(f"\n  Curb verdict: [{res['verdict']}]  reason: {res['reason']}")
    assert res["verdict"] == "DENY", res
    assert settler.call_count == 0, "settler must NOT be called on DENY"
    assert res["settlement_ref"] is None
    audit.checkpoint()
    ok, errors = Verifier().verify(audit, mandates=store)
    assert ok, errors
    print("  RESULT: Curb refused a REAL on-network quote before any payment was "
          "created. No outgoing payment exists; audit chain VALID.")


def main() -> int:
    missing = [k for k in _REQUIRED if not os.environ.get(k)]
    if missing:
        print(f"Missing env: {', '.join(missing)}", file=sys.stderr)
        print("Set OP_WALLET_ADDRESS, OP_KEY_ID, OP_PRIVATE_KEY_PATH, "
              "OP_RECEIVER_WALLET_ADDRESS (see examples/openpayments-live/README.md).",
              file=sys.stderr)
        return 2

    print("\n  CURB x Open Payments - LIVE test-network demo")
    print("  Node drives Open Payments/GNAP; Curb decides in-path and owns the audit; "
          "Curb never holds funds.")
    tmpdir = tempfile.mkdtemp(prefix="curb_op_live_")

    scenario_deny(tmpdir)

    print("\n  For the settled ALLOW path (creates a REAL outgoing payment), use the "
          "two-step flow:\n"
          "    1. node examples/openpayments-live/op-helper.mjs prepare   (prints a consent URL)\n"
          "    2. approve it in your browser\n"
          "    3. <python> examples/openpayments_live_settle.py           (Curb decides + settles)")
    print(f"\n  Logs under: {tmpdir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
