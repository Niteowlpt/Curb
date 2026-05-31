# Curb — Design Specification

> **Curb** *(working name; alternatives: Warrant, Tollgate, Reins)* — an open,
> rail-neutral **spend-firewall + mandate-governance + audit layer** for AI-agent
> payments. It decides whether an agent's payment may proceed, enforces that
> decision in the request path *before* money moves, and emits a tamper-evident
> record that doubles as dispute evidence and an EU AI Act compliance log.

Status: design draft · Date: 2026-05-27 · License intent: EUPL-1.2 (core),
Apache-2.0 (SDKs/adapters), CC-BY-4.0 (spec)

---

## 1. Why this exists

Every other layer of the agent-payments stack is taken and defended:

| Layer | Owned by | Curb's relationship |
|---|---|---|
| Mandate envelope | AP2 (Google→FIDO, Apache-2.0) | **Consumes** AP2 mandates; does not recreate |
| Settlement rails | x402/MPP (Linux Foundation), GNU Taler | **Sits above**; an adapter per rail |
| Card-rail agent identity | Visa TAP, Mastercard Agent Pay | **Consumes** the identity it asserts |
| Merchant bot-vs-agent | RFC 9421 + Web Bot Auth | Out of scope |

The layer **nobody owns neutrally** is governance + accountability *above*
settlement:

- **Enforcement is missing.** Dashboards, provider caps, and Slack alerts
  *observe*; they don't sit in the request path and *refuse*. Documented
  consequence: runaway agent loops producing $47K and $87K bills, ~70% of it
  invisible retries; CSA reports 65% of agent-running enterprises had an
  incident, a third with direct financial loss.
- **Revocation is missing.** AP2 mandates are non-repudiable by design and have
  **no in-protocol revocation** before TTL expiry. One-time approvals are not
  versioned policy objects.
- **Neutral audit is missing.** The dispute/audit side is owned by Visa and
  Mastercard — who own the rails *and* the rulebook and so cannot be neutral
  referees. There is no open, portable format linking a signed mandate to a
  chargeback-defense / regulator-ready evidence bundle.

The closed players (Payman, SolvaPay, Portal26) each do one slice on one rail.
Curb is the **open, rail-agnostic** layer that unifies *enforce + revoke + audit*
— and is positioned exactly where the incumbents are structurally disqualified.

## 1a. Prior art & why this survives a competition check (verified 2026-05-27)

A targeted competition sweep confirmed the payment-specific core is unclaimed,
and reshaped the build from "reimplement everything" to "compose commodity
primitives + build the thin payment layer."

- **Microsoft Agent Governance Toolkit (AGT, v3.7.0, MIT)** — has **zero**
  payment/spend/budget capability; governs agent *actions* (tool/data access,
  call rates), not money. Not a competitor. **It is the substrate**: reuse its
  Merkle audit + Decision-BOM + AI-Act mappings, DID identity + delegation, and
  in-path interception harness. Curb adds the money layer above it.
- **Payman** — real payment enforcement but **closed**, custodial, single-
  ecosystem (Fifth Third/Stripe/USDC). Not embeddable, not rail-neutral.
- **Portal26** — closed; LLM-*token* spend, not payment-rail.
- **SolvaPay** — open SDK but *inbound* paywall/monetization (opposite
  direction), Stripe-coupled.
- **LLM gateways** (LiteLLM/Portkey/Helicone) — wrong layer: token-cost
  accounting, not money-movement authorization.
- **AP2** — *expresses* mandate limits but by design **does not enforce** them;
  the enforcement layer is the unbuilt gap. Curb consumes AP2 mandates.
- **PaySentry & Sardis** (both MIT) — pitch the exact thing but are 5-star /
  0-fork pre-production scaffolds: mock rails, **no two-phase reserve/commit/
  release**, missing concurrency/velocity/retry-storm, no Taler. Design
  references to leapfrog, not incumbents.

**The unclaimed wedge** (exists in no open project): the **two-phase
reserve/commit/release budget model**, **true rail-neutrality including GNU
Taler**, and the **dispute-evidence schema**. Everything else Curb composes.

## 2. What Curb is NOT (the regulatory bright lines)

Curb is a **technical service provider** under PSD3/PSR: it supports payment
services without ever entering possession of funds. To stay outside the
payment-institution authorization perimeter, Curb **must never**:

1. **Hold, possess, or control funds** — not transiently, not in escrow, not via
   a pooled or custodial wallet.
2. **Place or initiate the payment order itself** — including "at the request of
   the payee" (PSD3 widened the PIS definition to capture payee-side initiation
   even with no fund possession).
3. **Perform the SCA decision on a PSP's behalf** — that triggers outsourcing,
   DORA, and direct fraud liability.
4. **Intermediate in the payer↔bank instruction chain.**

Curb's safe zone is exactly five verbs: **define, sign, verify, log, refuse.**
A licensed PSP / EUDI Wallet / settlement rail moves the money and does SCA.
(AP2's "does not move dollars" architecture is the proof this posture scales.)

This boundary is not incidental — it is the product's defensibility *and* its
grant eligibility. It is enforced as a design invariant (§10) and re-checked in
the threat model (§11).

## 3. Design principles

- **In-path or it doesn't count.** Enforcement happens at a Policy Enforcement
  Point the agent's payment traffic *must* traverse. Out-of-band observation is
  explicitly not the product.
- **Fail-closed.** If the decision engine is unreachable, a mandate is
  unverifiable, or a budget reservation cannot be confirmed atomically → **DENY**.
- **Rail-neutral by normalization.** All rails map to one `PaymentIntent`
  (§5.3); all decisions are made on that object; rail differences live only in
  adapters (§9).
- **Independently verifiable.** The audit trail is hash-chained and signed; a
  standalone offline CLI can re-derive and verify it without trusting the
  service. (This is the property NLnet's funded projects share.)
- **Most-restrictive-wins composition.** Multiple mandates over one agent
  (e.g. employer + end-user) compose by intersection, never union.
- **Never touches funds.** A structural invariant, asserted in code and tests.

## 4. Architecture

```
                          ┌───────────────────────────────────────────┐
   AI agent               │                  CURB                      │
   (LLM + tools)          │                                            │
        │                 │   ┌──────────────┐      ┌──────────────┐   │
        │  payment intent │   │ Policy        │      │ Mandate store│   │
        ▼                 │   │ Decision Pt   │◄────►│ (versioned,  │   │
  ┌───────────┐  intercept│   │ (PDP, Rust)   │      │  revocable)  │   │
  │   PEP     │──────────►│   └──────┬───────┘       └──────────────┘   │
  │ proxy /   │           │          │ ALLOW / DENY / STEP_UP            │
  │ SDK mw /  │◄──────────│   ┌──────▼───────┐       ┌──────────────┐   │
  │ MCP wrap  │  decision │   │ Budget engine│       │ Audit engine │   │
  └─────┬─────┘           │   │ (Redis,      │       │ (hash-chain  │   │
        │ ALLOW           │   │  reserve/    │       │  + signed    │   │
        ▼                 │   │  commit/     │       │  checkpoints)│   │
  ┌───────────┐           │   │  release)    │       └──────┬───────┘   │
  │Rail adapter│          │   └──────────────┘              │           │
  │x402/Taler/ │          └────────────────────────────────┼───────────┘
  │AP2-card    │                                            │
  └─────┬──────┘                                    ┌───────▼────────┐
        │ (money moves HERE, outside Curb)          │ Verifier CLI   │
        ▼                                           │ + dispute /    │
   Licensed PSP / exchange / card rail              │ AI-Act export  │
                                                    └────────────────┘
```

**Components**

- **PEP — Policy Enforcement Point.** The interceptor. Three form factors
  (§9): an egress HTTP/SOCKS proxy, SDK middleware (Python/TS), and an MCP-tool
  wrapper. Builds a `PaymentIntent`, calls the PDP, and acts on the verdict.
- **PDP — Policy Decision Point.** Stateless evaluator (Rust). Verifies the
  citing mandate's signature and status, evaluates scope, asks the budget
  engine to reserve, and returns `ALLOW | DENY(reason) | STEP_UP(challenge)`.
- **Mandate store.** Versioned, revocable mandates (§5.1). Postgres.
- **Budget engine.** Atomic reserve/commit/release counters + velocity +
  concurrency + retry-storm circuit breaker (§6). Redis with Lua for atomicity.
- **Audit engine.** Append-only, hash-chained, periodically signed (§7) —
  backed by **Tessera** (embedded), not a hand-rolled table; optional Rekor
  anchoring. Curb's new work is the record *schema* + dispute-evidence export.
- **Verifier CLI.** Offline re-derivation + signature check + decision↔mandate
  conformance + dispute/AI-Act export (§7.3).
- **Rail adapters.** Normalize each rail to/from `PaymentIntent` (§9).

## 5. Data model

All objects are canonicalized with JCS (RFC 8785) before hashing/signing.
Signatures are Ed25519 in JWS/COSE envelopes.

### 5.1 Mandate

A signed, scoped, revocable, versioned grant of payment authority from a
principal to an agent.

```jsonc
{
  "mandate_id":   "mnd_01H....",          // stable across versions
  "version":      3,                       // monotonic; higher supersedes
  "principal_id": "did:web:acme.example",  // human/org granting authority
  "subject":      { "agent_id": "did:key:z6Mk...", "group": null },
  "issued_at":    "2026-05-27T10:00:00Z",
  "not_before":   "2026-05-27T10:00:00Z",
  "expires_at":   "2026-06-27T10:00:00Z",  // TTL — hard stop
  "status":       "active",                // active|revoked|superseded|expired
  "scope": {
    "rails":            ["x402", "taler", "ap2-card"],
    "per_tx_max":       { "value": "5.00", "currency": "EUR" },
    "budgets": [
      { "window": "total",   "cap": { "value": "200.00", "currency": "EUR" } },
      { "window": "per_day", "cap": { "value": "50.00",  "currency": "EUR" } }
    ],
    "velocity":         { "max_count": 100, "window_seconds": 3600 },
    "concurrency_max":  4,
    "iteration_cap_per_run": 500,
    "counterparties":   { "mode": "allow", "ids": ["merchant:openai", "api:*.weather.example"] },
    "categories":       { "mode": "deny",  "ids": ["mcc:7995" /* gambling */] }
  },
  "step_up": {
    "triggers": [ { "per_tx_over": { "value": "20.00", "currency": "EUR" } },
                  { "new_counterparty": true } ],
    "method":   "human-approval"           // or "reauth"
  },
  "parents":   ["mnd_employerPolicy01"],   // multi-principal: ALL parents intersected
  "ap2_ref":   "urn:ap2:cart:...",         // optional link to an imported AP2 mandate
  "issuer_sig": "<JWS over JCS(this minus issuer_sig)>"
}
```

Key semantics:

- **Versioning.** A new `version` for the same `mandate_id` supersedes the prior
  (which becomes `superseded`). The PDP always resolves to the current version.
- **Multi-principal = intersection.** Effective scope = the most-restrictive
  combination of this mandate and every `parents[]` mandate. Employer caps and
  user caps both bind; the lower wins on every dimension.
- **Currency normalization.** Budgets may be denominated in fiat, stablecoin, or
  Taler KUDOS; a pluggable rate oracle (configurable, auditable) converts at
  decision time and the rate used is recorded in the audit entry.

### 5.2 Policy object (standalone, reusable)

Mandates may reference a named, versioned `Policy` instead of inlining `scope`,
so an org can maintain one policy and issue many mandates against it. Same scope
grammar as §5.1; `policy_id` + `version`; mandates carry `policy_ref`.

### 5.3 PaymentIntent (the rail-neutral decision object)

Built by the PEP from whatever the rail exposes. This is the *only* thing the
PDP reasons about.

```jsonc
{
  "intent_id":   "int_01H....",
  "agent_id":    "did:key:z6Mk...",
  "principal_id":"did:web:acme.example",
  "mandate_ref": { "mandate_id": "mnd_01H...", "version": 3 },
  "rail":        "x402",
  "amount":      { "value": "0.05", "currency": "USDC" },
  "counterparty":{ "id": "api:emblem.example", "type": "api",
                   "display": "EmblemAI market-query", "address": "0x..." },
  "category":    "mcc:7372",
  "resource":    "https://api.emblem.example/v1/quote",   // for metering
  "context":     { "run_id": "run_88", "session_id": "s_12",
                   "parent_intent_id": null,
                   "timestamp": "2026-05-27T10:05:01Z",
                   "nonce": "b64..." }                      // replay protection
}
```

### 5.4 Decision record

```jsonc
{
  "intent_id": "int_01H...",
  "verdict":   "ALLOW",                 // ALLOW | DENY | STEP_UP
  "reason":    "within scope; reserved 0.05 USDC against per_day budget",
  "rule_path": ["mandate.v3", "budget.per_day", "velocity.ok"],
  "reservation": { "id": "rsv_...", "expires_at": "2026-05-27T10:05:31Z" },
  "rate_used": null,                     // FX rate if currency conversion applied
  "decided_at":"2026-05-27T10:05:01Z",
  "pdp_id":    "curb-pdp-eu-1"
}
```

### 5.5 Audit entry (hash-chained)

```jsonc
{
  "seq":        10427,
  "prev_hash":  "sha256:...",
  "intent":     { /* §5.3 */ },
  "decision":   { /* §5.4 */ },
  "mandate_snapshot": { "mandate_id": "...", "version": 3, "scope_hash": "sha256:..." },
  "outcome":    { "state": "settled",     // settled|failed|refused|step_up_pending
                  "settlement_ref": "x402:0xtxhash...", // rail tx id, NOT held by Curb
                  "observed_at": "2026-05-27T10:05:03Z" },
  "entry_hash": "sha256(prev_hash || JCS(entry minus entry_hash))"
}
```

### 5.6 Revocation record

```jsonc
{ "mandate_id": "mnd_01H...", "revoked_at": "...", "by": "did:web:acme.example",
  "reason": "agent compromised", "sig": "<JWS>" }
```

## 6. Enforcement semantics (the spend firewall)

The budget engine is the heart of "refuse, don't observe." All counter
operations are atomic (Redis Lua) to survive concurrent agent calls.

**Two-phase reservation** (handles failed/never-confirmed settlement and retry
storms — the documented "70% invisible retries" failure):

1. **Reserve** — PDP atomically decrements available budget by `amount`, returns
   a `reservation` with short TTL. If insufficient → `DENY`.
2. **Commit** — on confirmed settlement, PEP commits the reservation (reservation
   → spent). Idempotent on `intent_id`.
3. **Release** — on failure/timeout/no-confirmation within TTL, the reservation
   auto-expires and budget is restored. A retry reuses the same `intent_id`
   (idempotency key) and does **not** double-reserve.

**Controls, all fail-closed:**

| Control | Rule | Failure addressed |
|---|---|---|
| Cumulative budget | per-window caps (total/day/hour/run) via reservation | runaway total spend |
| Per-transaction max | `amount ≤ per_tx_max` | single oversized buy |
| Velocity | ≤ `max_count` per `window_seconds` | rapid-fire loops |
| Concurrency | ≤ `concurrency_max` in-flight reservations | parallel fan-out burn |
| Iteration cap | ≤ `iteration_cap_per_run` decisions per `run_id` | infinite loops |
| Retry-storm breaker | open circuit after N failures per (agent,counterparty) window → DENY + backoff | the $47K retry loop |
| Counterparty | allow/deny list + glob patterns | exfiltration to attacker payee |
| Category | allow/deny MCC-like taxonomy | disallowed merchant types |
| Rail | `rail ∈ scope.rails` | unapproved settlement path |

**Worst-case pre-flight (admission control).** When a `run_id` first appears,
the PDP computes the theoretical maximum burn
`iteration_cap × per_tx_max × concurrency` and, if it exceeds remaining budget,
can refuse to admit the run (or down-scope it) — failing *before* the first call
rather than after the ten-thousandth.

**STEP_UP.** When a `step_up.trigger` fires, the verdict is `STEP_UP` with a
challenge handle. The PEP holds the call and surfaces an approval request
(webhook/callback to the principal). Approval yields a one-shot, scope-narrowed
sub-mandate; denial or timeout → `DENY`. Curb never executes the payment — it
only releases the hold back to the agent's own rail client.

## 7. Audit, dispute evidence, and AI Act compliance

### 7.1 Tamper-evident log

Every decision (ALLOW, DENY, STEP_UP) writes an append-only entry whose
`entry_hash` chains the `prev_hash` (§5.5). Periodically (every N entries or T
seconds) the audit engine signs the current head hash → a **checkpoint**
(Ed25519). Checkpoints may optionally be published to an external transparency
log (Sigstore Rekor-style) so even Curb's operator cannot rewrite history
undetected.

### 7.2 Dispute-evidence bundle

A portable, signed export for one disputed transaction, containing exactly what
a card issuer / regulator / counterparty needs to adjudicate liability:

- the **mandate** (scope, principal, agent, version) at the time of decision,
- the **intent chain** (incl. imported AP2 Intent→Cart→Payment mandates if
  present) and consent timestamp,
- the **decision record** (which rule path authorized it),
- the **settlement reference** (rail tx id — Curb never held the funds),
- a **hash-chain inclusion proof** + the signed checkpoint covering it.

Emitted as signed JSON + a human-readable PDF. This is the format that does not
exist today; it is the artifact that drops agent-dispute loss rates back toward
human-transaction rates.

### 7.3 EU AI Act (Art 26 / Art 86) mapping

| Obligation (high-risk deployer) | Curb feature |
|---|---|
| Automatic event logging over lifetime | the audit log *is* the event log |
| Log retention ≥ 6 months | configurable retention + export-before-purge |
| Human oversight with authority to intervene | STEP_UP + revocation |
| Art 86 right to explanation of an automated decision | `explain(intent_id)` → human-readable render of the decision record (which mandate, which rule, what scope) |

Because all of this touches *records*, not funds, it sits entirely outside the
PSD3 payment perimeter (§2) while riding the Aug-2026 AI Act demand wave.

## 8. Request lifecycle (sequence)

```
1. Agent attempts a payment (HTTP 402, AP2 cart, Taler pay, …)
2. PEP intercepts → builds PaymentIntent (§5.3), attaches mandate_ref + nonce
3. PEP → PDP: decide(intent)
4. PDP verifies mandate sig + status (fail-closed if unverifiable/revoked/expired)
5. PDP checks scope (rail, counterparty, category, per_tx_max, velocity, …)
6. PDP → budget engine: reserve(amount)  [atomic]  → reservation | INSUFFICIENT
7. PDP returns ALLOW | DENY(reason) | STEP_UP(challenge)
   • DENY    → PEP blocks; audit append (outcome=refused); agent gets 4xx
   • STEP_UP → PEP holds; principal approves/denies; loop to 7 or DENY
   • ALLOW   → continue
8. PEP lets the agent's OWN rail client execute the payment (money moves here,
   outside Curb) → settlement_ref
9. PEP → PDP: commit(reservation, settlement_ref)   [or release on failure]
10. Audit engine appends hash-chained entry (intent+decision+outcome); checkpoint
    if due
```

Bypass note (critical, see §11): steps 2–9 only bind if the agent's payment
egress *must* pass through the PEP. Deployment must guarantee that position.

## 9. Integration surfaces

- **Egress proxy** (HTTP/SOCKS): transparent interception of x402 `402` flows
  and outbound HTTP to payment endpoints. Strongest guarantee when combined with
  network egress policy (agent can reach rails *only* via the proxy).
- **SDK middleware** (Python, TypeScript): wraps the agent's payment/HTTP client
  (e.g. an x402 client, an AP2 client). Lowest-friction for app developers.
- **MCP-tool wrapper**: wraps paid tool calls exposed via MCP, since agents
  increasingly transact through MCP servers. Enforces per-tool / per-call
  budgets and writes the same audit trail.
- **AP2 import**: ingest an AP2 Intent/Cart/Payment mandate (W3C VC) and derive
  a Curb mandate (`ap2_ref` linkage) so Curb governs spend AP2 only authorizes.

## 10. Rail adapters

Each adapter maps a rail to/from `PaymentIntent` and reports settlement back for
commit/release. None of them ever route funds *through* Curb.

- **x402** — parse `402 Payment Required` + payment requirements; map asset/amount
  → intent; observe the facilitator's settlement response → `settlement_ref`.
- **Open Payments (Interledger)** — map an Open Payments **quote** → intent
  (governing the sender's `debitAmount`, already in minor units), then let the
  Interledger `open-payments` client create the **outgoing payment** against an
  authorized **GNAP grant**; the returned outgoing-payment resource id (URL) is
  the `settlement_ref`. See §10a for how Curb composes *above* the GNAP grant
  limits. The sender's account servicing entity moves funds; Curb never holds
  them.
- **GNU Taler** — bind to a Taler wallet under a Curb mandate (caps/expiry/
  allowlist), leveraging Taler's existing age-restriction/KYC inheritance and
  auditor hooks. *This adapter is what makes Curb eligible for NLnet's NGI TALER
  fund.* The Taler exchange moves funds and does KYC; Curb signs and bounds.
- **AP2-card** — consume the AP2 mandate + the card-rail (TAP/Agent Pay) agent
  identity; govern and audit; let the PSP settle.
- **SEPA-CT (stub)** — illustrative adapter against a licensed PSP sandbox; shows
  the model spans fiat without Curb ever touching funds.

### 10a. Open Payments / Interledger: composing *above* GNAP grant limits

Open Payments already has an authorization layer: a sender obtains a **GNAP
grant** from their account servicing entity's authorization server, and that
grant caps a *single* payment relationship — one wallet, a per-grant debit limit,
an interval. Curb does not replace it; it sits **above** it and adds exactly the
governance the per-grant limit cannot express:

- **In-path, fail-closed.** Curb decides *before* the `open-payments` client is
  ever asked to create the outgoing payment. If the mandate is missing/revoked/
  expired, the rail is out of scope, or the budget reservation can't be confirmed,
  Curb returns DENY and the outgoing payment is never created — the GNAP grant
  alone would have permitted it.
- **Cross-rail, one budget.** A GNAP grant governs one Open Payments relationship
  in isolation. Curb's mandate spans *all* rails (x402, Open Payments, …) against
  one cumulative budget, so a spend on Open Payments and a spend on x402 draw down
  the *same* cap. No per-grant limit can see the other rail.
- **Revocable.** GNAP grants are valid until their own expiry; Curb mandates are
  versioned and **revocable in-protocol**, so a principal can stop *all* future
  spend across every grant immediately, without waiting for each grant's TTL.
- **Counterparty-scoped + retry-storm aware.** Curb enforces counterparty allow/
  deny (the `receiver` incoming-payment URL) and a per-(agent, counterparty)
  retry-storm breaker across grants — limits a single grant's debit cap can't
  encode.
- **Two-phase reserve/commit/release.** Curb holds budget on reserve, commits only
  on a confirmed outgoing-payment resource, and releases on failure — so a failed
  or never-confirmed outgoing payment never silently burns budget under a retry
  loop.
- **Portable signed audit.** Every decision (incl. the outgoing-payment URL as
  `settlement_ref`) lands in the same hash-chained, signed audit log and
  dispute-evidence bundle — independent of the OP authorization server's own
  records.

Net: the OP authorization server enforces *per-grant* limits; Curb enforces the
*cross-rail, revocable, counterparty-scoped, two-phase* policy on top, and Curb
still never holds funds — the sender's ASE moves the money.

## 11. Threat model

**Curb defends against:**

- Runaway / over-budget spend — in-path, fail-closed enforcement with admission
  control.
- Over-scope — counterparty/category/rail/velocity violations refused.
- Replay / double-spend — `nonce` dedup + idempotent reservations on `intent_id`.
- Post-hoc audit tampering — hash chain + signed (optionally published)
  checkpoints.
- Expired / revoked mandate use — fail-closed verification + short-TTL re-check
  + revocation registry.

**Explicitly OUT of scope (and the complementary layer that owns it):**

- **Pre-mandate intent integrity / prompt injection.** If a compromised agent
  produces a payment that is *within scope* to an *allowed* counterparty, Curb
  allows it — that is the mandate's definition of "authorized." Curb shrinks the
  blast radius (caps, allowlists, step-up on new counterparties) but is **not**
  an injection defense. That belongs to a separate AgentCard-signature /
  intent-verification layer (a distinct project).
- **Agent identity establishment.** Curb *consumes* an agent identity (from AP2/
  TAP/ERC-8004/a signed key) and can refuse unsigned identities, but it does not
  *establish* which agent is which.
- **Path bypass.** Curb governs only traffic that traverses the PEP. If an agent
  can reach a rail without the PEP, Curb is blind. Mitigation is deployment-level:
  egress proxy as sole network path, or the agent's only payment client being the
  Curb SDK. This limitation is documented, not hidden.
- **Fund movement.** By invariant Curb never moves money, so it cannot reverse a
  settled payment — only refuse the *next* one and record the last.

## 12. Technology stack

Principle: **compose commodity primitives, build only the payment-specific core.**

| Concern | Choice | Rationale |
|---|---|---|
| PDP core | **Rust** | hot-path latency, memory safety, strong crypto crates |
| API | gRPC + HTTP/JSON | SDKs over gRPC; proxy/webhooks over HTTP |
| Policy gate | **Cedar** (`cedar-policy` Rust crate) | ~4–5µs deny-by-default eval. **Money as integer minor units** — Cedar has no float/division and silently fails-open on overflow. Curb passes the running budget total into Cedar `context`; the engine is the gate, **not** the accountant. (OPA/Rego if Go-based.) |
| Stateful budget ledger | **Redis + Lua** | atomic reserve/commit/release, velocity & concurrency windows — **Curb's novel core**, not a commodity primitive |
| Mandate store | **Postgres** | versioned, revocable mandates |
| Tamper-evident audit | **Tessera** (transparency-dev, Apache-2.0) | embedded tile-based hash-chained log — **don't hand-roll it**, and **avoid immudb** (relicensed to BSL-1.1, a hazard for a commercial build) |
| Identity / AI-Act mapping (optional substrate) | **Microsoft AGT** (MIT) | reuse its DID identity + delegation + Decision-BOM / AI-Act mappings instead of reimplementing; Curb adds the money layer above |
| Crypto | **Ed25519**, JWS/COSE, JCS (RFC 8785) | sign mandates + checkpoints; **money/IDs as strings** in signed payloads (JCS coerces numbers to IEEE-754 doubles) |
| Enforcement | egress proxy + Python/TS SDK + MCP wrapper | cover the three ways agents transact |
| Verifier | standalone **Rust CLI** | offline, trust-no-server verification |
| Transparency (opt.) | anchor Tessera checkpoints to Sigstore **Rekor** | external tamper-evidence for dispute bundles |

**Licensing:** EUPL-1.2 for the core (matches the Autogram / Open Terms Archive
pattern NLnet funds), Apache-2.0 for SDKs/adapters (frictionless adoption),
CC-BY-4.0 for the spec.

## 13. Deliverables / phasing (maps to an NGI grant)

| # | Deliverable | Notes |
|---|---|---|
| D1 | **Spec**: mandate + policy + intent + decision + audit-entry schemas (JSON Schema) + canonicalization rules | the commons artifact others can implement |
| D2 | **PDP core** + **budget ledger** (two-phase reserve/commit/release, velocity, concurrency, iteration cap, retry-storm breaker) + Cedar policy gate + versioned mandate store + revocation | the firewall — the novel core |
| D3 | **Audit** (Tessera-backed) + **Verifier CLI** + dispute-evidence export + `explain()` (Art 86) | compose Tessera, don't hand-roll; the schema + export are the new work |
| D4 | **Enforcement points**: egress proxy + Python SDK + TS SDK + MCP wrapper | adoption surface |
| D5 | **Rail adapters**: x402 + **GNU Taler** + AP2 mandate import | Taler adapter → NGI TALER eligibility |
| D6 | **Conformance suite** + threat-model doc + external security review + adoption pack | NLnet-standard rigor |

Indicative budget shape: ~€42–50k (maintainer time-dominant + security review +
legal/licensing + docs/translation), matching the prior NGI proposal template.

## 14. Open-standards alignment

- **AP2 / W3C Verifiable Credentials** — import as mandate source.
- **RFC 9421 (HTTP Message Signatures)** — verify agent-signed requests at the PEP.
- **RFC 8785 (JCS)** — canonical JSON for all hashing/signing.
- **OpenTelemetry** — emit decision spans alongside the audit log for ops.
- **GNU Taler** — first-class settlement adapter (and the NGI TALER nexus).
- **EUDI Wallet** — future: accept an EUDI-bound principal credential as the
  mandate issuer (this is the separate "EUDI ↔ mandate bridge" idea; Curb is the
  consumer side of it).

## 15. Open questions

1. **Name + repo/governance.** Curb vs Warrant vs Tollgate; neutral GitHub org
   with a non-affiliated co-maintainer (the NLnet separation pattern).
2. **Reservation TTL defaults** per rail (crypto finality latency varies).
3. **Cross-PDP budget consistency** if horizontally scaled (single Redis vs
   sharded with per-mandate affinity).
4. **How much of EUDI to pull in now** vs leave to the companion bridge project.
5. **Whether to ship the dispute-evidence PDF renderer in D3 or defer to D6.**
