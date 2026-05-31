#!/usr/bin/env python3
"""Curb x Open Payments - LIVE settle (phase 2). Run AFTER approving the consent URL
printed by `node op-helper.mjs prepare`.

Curb makes the in-path ALLOW decision against a bounded mandate; on ALLOW it creates
the REAL outgoing payment via `node op-helper.mjs finish` and records it in a verified
audit chain. Curb never holds funds and never creates the payment unless it ALLOWed it.

Env from `prepare`: OP_QUOTE_ID, OP_QUOTE_RECEIVER, OP_QUOTE_DEBIT_JSON,
                    OP_CONTINUE_URI, OP_CONTINUE_TOKEN
Plus client creds:  OP_WALLET_ADDRESS, OP_KEY_ID, OP_PRIVATE_KEY_PATH
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
_ROOT = str(Path(__file__).resolve().parent.parent)
for _p in (_ROOT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from curb.rails import OpenPaymentsSettler, build_intent_from_quote
from curb.verifier import Verifier
from openpayments_live_demo import _mandate, _node, _quote_dict, _stack

_REQUIRED = (
    "OP_WALLET_ADDRESS",
    "OP_KEY_ID",
    "OP_PRIVATE_KEY_PATH",
    "OP_QUOTE_ID",
    "OP_QUOTE_RECEIVER",
    "OP_QUOTE_DEBIT_JSON",
    "OP_CONTINUE_URI",
    "OP_CONTINUE_TOKEN",
)


class FinishClient:
    """Phase-2 settler client: completes the already-approved grant and creates the
    outgoing payment via the Node helper's `finish` command. .id is the settlement_ref."""

    def create_outgoing_payment(self, intent) -> dict:
        res = _node(
            "finish",
            {
                "OP_QUOTE_ID": os.environ["OP_QUOTE_ID"],
                "OP_CONTINUE_URI": os.environ["OP_CONTINUE_URI"],
                "OP_CONTINUE_TOKEN": os.environ["OP_CONTINUE_TOKEN"],
            },
        )
        return res["outgoingPayment"]


def main() -> int:
    missing = [k for k in _REQUIRED if not os.environ.get(k)]
    if missing:
        print(f"Missing env: {', '.join(missing)}", file=sys.stderr)
        print(
            "Run `node examples/openpayments-live/op-helper.mjs prepare` first, approve "
            "the consent URL, then export OP_QUOTE_ID, OP_QUOTE_RECEIVER, "
            "OP_QUOTE_DEBIT_JSON, OP_CONTINUE_URI, OP_CONTINUE_TOKEN from its output.",
            file=sys.stderr,
        )
        return 2

    quote = {
        "id": os.environ["OP_QUOTE_ID"],
        "receiver": os.environ["OP_QUOTE_RECEIVER"],
        "debitAmount": json.loads(os.environ["OP_QUOTE_DEBIT_JSON"]),
    }
    print("\n  CURB x Open Payments - LIVE settle (phase 2)")
    print(f"  quote: {quote['id']}  debitAmount={quote['debitAmount']}")

    tmpdir = tempfile.mkdtemp(prefix="curb_op_settle_")
    settler = OpenPaymentsSettler(client=FinishClient())
    ep, pdp, ledger, store, audit = _stack(settler, os.path.join(tmpdir, "settle.jsonl"))
    m = _mandate(per_tx="50.00", total="100.00")
    store.put(m)

    intent = build_intent_from_quote(
        _quote_dict(quote),
        mandate_id=m.mandate_id,
        agent_id=m.subject_agent_id,
        principal_id=m.principal_id,
        run_id="live_settle",
    )
    res = ep.pay(intent)  # ALLOW -> settler runs `node finish` to create the payment
    print(f"\n  Curb verdict: [{res['verdict']}]  reason: {res['reason']}")
    print(f"  settlement_ref (outgoing-payment URL): {res['settlement_ref']}")
    assert res["verdict"] == "ALLOW", res
    assert res["settlement_ref"], "expected a real outgoing-payment URL"

    audit.checkpoint()
    ok, errors = Verifier().verify(audit, mandates=store)
    assert ok, errors
    print(
        "  RESULT: Curb ALLOWed under a bounded mandate; a REAL outgoing payment was "
        "created on the Interledger test network and recorded in the verified audit chain."
    )
    print(f"\n  Logs under: {tmpdir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
