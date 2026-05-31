"""LIVE Open Payments integration test (Interledger test network).

Skip-gated: runs ONLY when the OP_* creds are present and `node` is on PATH.
Never runs in the normal offline suite, so the 133 offline tests stay green and
network-free. It exercises the part that needs neither funding nor consent: fetch
a REAL quote from the test network, then prove Curb refuses it in-path against a
mandate whose per-tx cap is below the quote (the settler is never called, so no
outgoing payment is created).

Run it explicitly with creds set:
    OP_WALLET_ADDRESS=... OP_KEY_ID=... OP_PRIVATE_KEY_PATH=... \
    OP_RECEIVER_WALLET_ADDRESS=... <python> -m pytest tests/test_rails_open_payments_live.py -v
"""
from __future__ import annotations

import os
import shutil
import sys
from datetime import timedelta
from pathlib import Path

import pytest

_REQUIRED = ("OP_WALLET_ADDRESS", "OP_KEY_ID", "OP_PRIVATE_KEY_PATH", "OP_RECEIVER_WALLET_ADDRESS")

pytestmark = pytest.mark.skipif(
    any(not os.environ.get(k) for k in _REQUIRED) or shutil.which("node") is None,
    reason="live Open Payments creds (OP_*) + node required; offline suite skips this",
)

# Make the example's Node bridge importable.
_EXAMPLES = str(Path(__file__).resolve().parent.parent / "examples")
if _EXAMPLES not in sys.path:
    sys.path.insert(0, _EXAMPLES)


def _build_stack(settler, tmp_path):
    from curb.audit import AuditLog
    from curb.enforcement import EnforcementPoint
    from curb.ledger import Ledger
    from curb.pdp import PolicyDecisionPoint
    from curb.store import MandateStore

    ledger = Ledger()
    store = MandateStore()
    audit = AuditLog(str(tmp_path / "live.jsonl"), sign=True)
    pdp = PolicyDecisionPoint(ledger, store, audit)
    ep = EnforcementPoint(pdp, settler, audit)
    return ep, pdp, ledger, store, audit


def test_live_quote_is_denied_in_path_no_payment(tmp_path):
    from openpayments_live_demo import NodeOpClient, _quote_dict
    from curb.models import (
        BudgetCap,
        CounterpartyRule,
        Mandate,
        Money,
        Scope,
        Window,
        utcnow,
    )
    from curb.rails import OpenPaymentsSettler, build_intent_from_quote

    client = NodeOpClient()
    quote = client.get_quote(500)  # 5.00 EUR debit, fetched live

    # The live wallet is EUR/2; the rail maps debitAmount minor units directly.
    assert quote["debitAmount"]["assetCode"] == "EUR"
    assert int(quote["debitAmount"]["assetScale"]) == 2
    assert int(quote["debitAmount"]["value"]) == 500

    settler = OpenPaymentsSettler(client=client)
    ep, pdp, ledger, store, audit = _build_stack(settler, tmp_path)

    scope = Scope(
        rails=["open_payments"],
        per_tx_max=Money.parse("1.00", "EUR"),  # < 5.00 quote -> must DENY
        budgets=[BudgetCap(window=Window.TOTAL, cap=Money.parse("100.00", "EUR"))],
        counterparties=CounterpartyRule(mode="allow", patterns=["*"]),
    )
    m = Mandate(
        principal_id="user_curtis",
        subject_agent_id="agent_demo",
        expires_at=utcnow() + timedelta(hours=1),
        scope=scope,
    )
    store.put(m)

    intent = build_intent_from_quote(
        _quote_dict(quote),
        mandate_id=m.mandate_id,
        agent_id=m.subject_agent_id,
        principal_id=m.principal_id,
        run_id="live_test_deny",
    )
    assert intent.rail == "open_payments"
    assert intent.amount.minor == 500
    assert intent.amount.currency == "EUR"

    result = ep.pay(intent)

    assert result["verdict"] == "DENY", result
    assert result["settlement_ref"] is None
    assert settler.call_count == 0, "no outgoing payment may be created on DENY"
    assert len(audit.entries) == 1 and audit.entries[-1].outcome.state == "refused"
