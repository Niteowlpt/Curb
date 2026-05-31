# Curb MVP — module contract & coordination

This is the single source of truth for who builds what and how the pieces fit.
Read it before writing code. The data model in `curb/models.py` is **frozen** —
import from it, never edit it (message team-lead if you need a field).

## Goal of the MVP

Prove the wedge: a **two-phase budget firewall** (`reserve → settle → commit`,
or `release` on failure) for AI-agent payments over **x402**, with a
tamper-evident **audit** trail + **verifier**, demonstrated by a 3-scenario demo.

- Language: **Python 3.11**. Deps in `requirements.txt` (pydantic, cryptography,
  pytest). Don't add heavy deps without asking team-lead.
- **Zero infra**: storage is SQLite or in-process dicts. **No Redis, no Postgres,
  no Docker, no running servers.** The PDP is in-process (plain function calls).
- **Mock rails**: no testnet, no real funds. A fake settler returns success/
  failure deterministically. Two rails ship: mock **x402** and mock **Open
  Payments** (Interledger).
- Money is **integer minor units** (`curb.models.Money`). Never floats.

## Environment (decided 2026-05-27)

- **There is no `python`/`py` on PATH.** Use the bundled interpreter:
  `C:\claude\installer\dist\python\python.exe` (Python **3.12.3** — 3.11+ is fine).
- Run tests with: `C:\claude\installer\dist\python\python.exe -m pytest`
- Deps already present in that interpreter (pydantic 2.5.3, cryptography, pytest).
  `requirements.txt` relaxed to `pydantic>=2.5` to match. **No venv** for the MVP.
- A harmless `Unknown config option: timeout` pytest warning means `pytest-timeout`
  isn't installed — ignore it, or drop the `timeout` option from the pytest config.

## Architecture (in-process, single process)

```
demo.py / tests
      │
      ▼
EnforcementPoint (rails)  ──build PaymentIntent──►  PolicyDecisionPoint (core)
      │                                                  │ reserve()  → Ledger (core)
      │  on ALLOW: call mock x402 facilitator            │ verify mandate → MandateStore (core)
      │  settle → settlement_ref                         │ ALLOW / DENY / STEP_UP
      │  then pdp.commit(rsv, ref)  (or pdp.release)     ▼
      └───────────────────────────────────────────►  AuditSink (audit) .append(intent, decision, outcome)
                                                         │
                                            Verifier CLI re-derives + checks the chain
```

## Module ownership (edit ONLY your files)

| Owner | Files | Responsibility |
|---|---|---|
| **team-lead** | `curb/models.py`, `INTERFACES.md`, `demo.py` wiring review, integration | the contract + glue |
| **backend-core** | `curb/pdp.py`, `curb/ledger.py`, `curb/store.py`, `curb/policy.py` | `decide/commit/release`, two-phase ledger, mandate store, scope checks |
| **backend-rails** | `curb/rails/__init__.py`, `curb/rails/x402.py`, `curb/enforcement.py` | mock x402 facilitator + adapter; EnforcementPoint that drives the PDP |
| **backend-audit** | `curb/audit.py`, `curb/verifier.py`, `curb/dispute.py`, `curb/cli.py` | hash-chained signed audit log, verifier, dispute-evidence export, CLI |
| **test-engineer** | `tests/**`, `demo.py` | integration tests + the 3-scenario end-to-end demo |

If you must touch a file you don't own, message team-lead first. No worktrees
(not a git repo) — we share one working dir, so disjoint file ownership is how we
avoid collisions.

## The contract (import from `curb.models`)

Core types: `Money`, `Mandate`, `Scope`, `BudgetCap`, `Window`,
`CounterpartyRule`, `PaymentIntent`, `Reservation`, `Decision`, `Verdict`,
`Outcome`, `AuditEntry`. See `curb/models.py` for fields.

### backend-core API (`curb/pdp.py` — fill the stubs)

- `PolicyDecisionPoint.decide(intent: PaymentIntent) -> Decision`
  1. Load mandate via `MandateStore.get(intent.mandate_id, intent.mandate_version)`.
  2. **Fail-closed** → `DENY` if: mandate missing, revoked, expired, not yet
     valid, signature invalid (MVP: signature optional), or rail not in scope.
  3. Compute **effective scope** = intersection of the mandate's scope and every
     `parents[]` mandate (most-restrictive-wins) — MVP may support 1 level.
  4. Scope checks: `per_tx_max`, counterparty allow/deny (+ glob), velocity,
     concurrency, `iteration_cap_per_run`.
  5. **Reserve** against budgets via `Ledger.reserve(intent, scope)` (atomic).
     If insufficient → `DENY`. Else `ALLOW` with `reservation_id`.
  6. **Retry-storm breaker**: after N failed settlements per (agent, counterparty)
     in a window, open the circuit → `DENY` with backoff.
- `.commit(reservation_id, settlement_ref)` — reservation → committed (idempotent).
- `.release(reservation_id)` — reservation → released; budget restored.

**Counterparty semantics (LOCKED 2026-05-27):** an empty allow-rule — the frozen
model default `CounterpartyRule()` (mode="allow", empty ids/patterns) — means
**UNRESTRICTED** (permit any counterparty), NOT deny-all. To allow nothing, use
`mode="deny"` with pattern `"*"`. (MVP choice, consistent across core/tests;
production may reconsider deny-by-default. Note: fail-closed still governs mandate
validity — missing/revoked/expired/out-of-scope-rail → DENY.)

`Ledger` (`curb/ledger.py`) implements the **two-phase** primitive:
`reserve` (hold), `commit` (hold→spent), `release` (hold→returned), with auto-
expiry of stale holds. This is the novel core — make it correct under concurrent
calls (use a lock / SQLite transaction). Expose a `ReservationResult`
(`ok: bool`, `reservation: Reservation | None`, `reason: str`).

### backend-rails API

- `MockFacilitator.settle(intent) -> (ok: bool, settlement_ref: str|None)` —
  deterministic; configurable to force failure (for retry-storm/`release` tests).
- `EnforcementPoint.pay(intent: PaymentIntent) -> dict` — calls `pdp.decide`; on
  `ALLOW` calls the facilitator/settler, then `pdp.commit` (ok) or `pdp.release`
  (fail); on `DENY` returns refused. Always results in exactly one audit append.
- Provide a helper to build a `PaymentIntent` from a raw (mock) x402 402 challenge.
- **Open Payments (Interledger) rail** (`curb/rails/open_payments.py`):
  - `build_intent_from_quote(quote, mandate_id, agent_id, principal_id, ...)
    -> PaymentIntent` — maps an OP **quote** to an intent. Curb governs the
    sender, so the amount comes from `debitAmount` (already minor units:
    `value` + `assetScale`); built via `Money(currency, minor=int(value))`, NOT
    `Money.parse`. An exactness guard requires `assetScale ==
    CURRENCY_EXPONENT[currency]` (unknown currency / scale mismatch → ValueError).
    `rail="open_payments"`; counterparty/resource = the `receiver` URL.
  - `OpenPaymentsSettler.settle(intent) -> (ok, settlement_ref)` — duck-typed
    like `MockFacilitator`. Offline (no client) returns a deterministic
    `"op_<hash>"` ref; with an injected client it delegates to
    `client.create_outgoing_payment(intent)` and returns the resource `id`
    (outgoing-payment URL). Same `fail` / `fail_counterparties` /
    `force_failure` / `clear_failure` surface. PROD: the client creates the
    outgoing payment against an authorized GNAP grant; Curb holds no funds.

### backend-audit API

- `AuditLog.append(intent, decision, outcome) -> AuditEntry` — sets `seq`,
  `prev_hash`, `entry_hash = sha256(prev_hash + canonical(entry))`; persists
  (SQLite or JSONL). Periodically sign the head hash (Ed25519) → checkpoint.
- `Verifier.verify(log) -> (ok, errors)` — re-derive the chain, check signatures,
  check each decision is consistent with its cited mandate scope.
- `dispute.export(intent_id) -> dict` — bundle mandate + intent + decision +
  settlement_ref + inclusion proof (signed JSON; PDF optional/skip for MVP).
- `curb/cli.py` — `python -m curb.cli verify <logfile>` and `... dispute <intent_id>`.

## Definition of done (whole MVP)

`python demo.py` runs offline and shows three scenarios:
1. **Within budget** → ALLOW, mock settle, committed, one audit entry.
2. **Over budget** (cumulative or per-tx) → DENY, nothing settled, audit entry.
3. **Retry storm** (forced settlement failures) → reservations released, circuit
   opens, subsequent attempts DENY.
`python -m curb.cli verify <log>` reports the chain valid. `pytest` is green.

## Working rules

- Keep it small and runnable. MVP, not production. Note production swaps
  (Redis/Tessera/Cedar/Rust) in a `# PROD:` comment rather than building them.
- **Message team-lead** (a) after your first working increment, and (b) when done
  with a one-line summary. Mark your task complete via TaskUpdate.
- Run `pytest` for your own module before declaring done. Don't break imports.
