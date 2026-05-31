# Curb x Open Payments — live test-network demo

Proves Curb's Open Payments rail end-to-end against the **Interledger test network**
(`wallet.interledger-test.dev` / `ilp.interledger-test.dev`). Node drives the Open
Payments / GNAP wire protocol via the official `@interledger/open-payments` SDK; Curb
(Python) makes the in-path **ALLOW / DENY** decision against a bounded mandate and owns
the tamper-evident audit. **Curb never holds funds**, and never lets the outgoing
payment be created unless it ALLOWed it.

## Setup (one time)

```bash
npm install --prefix examples/openpayments-live @interledger/open-payments
```

Create a wallet at <https://wallet.interledger-test.dev> → make a wallet address →
**Settings → Developer Keys → Generate** (downloads `private.key`, shows a key ID).
Create a **second** wallet address to be the payee.

```bash
export OP_WALLET_ADDRESS="https://ilp.interledger-test.dev/<you>"
export OP_KEY_ID="<key-id>"
export OP_PRIVATE_KEY_PATH="/path/to/private.key"
export OP_RECEIVER_WALLET_ADDRESS="https://ilp.interledger-test.dev/<payee>"
```

## 1. Validate auth (no funds, no consent)

```bash
node examples/openpayments-live/validate-auth.mjs
```

Resolves your wallet and makes a signed, non-interactive incoming-payment grant —
confirms the key + key ID + RFC 9421 signing all work.

## 2. Run the demo

```bash
<python> examples/openpayments_live_demo.py
```

- **DENY** scenario (always): fetches a **real** quote, then Curb refuses it against a
  mandate whose per-tx cap is below the quote. The settler is never called → **no
  outgoing payment is created**. No funds, no consent needed.
- **ALLOW** scenario (only with `OP_LIVE_SETTLE=1`): a small in-budget quote → Curb
  ALLOWs → the settler drives the **interactive** outgoing-payment grant. The helper
  prints a consent URL to **stderr** — open it, approve, and it polls until the grant
  is issued, then creates a **real** outgoing payment whose URL becomes the
  `settlement_ref`. Needs play money on the sender wallet.

```bash
OP_LIVE_SETTLE=1 <python> examples/openpayments_live_demo.py
```

## Files

| File | Role |
|---|---|
| `op-helper.mjs` | Node: Open Payments/GNAP protocol driver (`quote`, `settle`) |
| `validate-auth.mjs` | Node: one-shot signed-request auth check |
| `../openpayments_live_demo.py` | Python: wires Curb's PDP + audit around the helper |
| `../../tests/test_rails_open_payments_live.py` | Skip-gated live DENY-path test |

`node_modules/` is git-ignored. The offline suite (`pytest curb -q`, 133 tests) does
not touch any of this and stays network-free.
