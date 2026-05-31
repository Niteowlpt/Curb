# Curb

**An open, rail-neutral spend-firewall + mandate-governance + audit layer for AI-agent payments.**

Curb decides whether an AI agent's payment may proceed, enforces that decision
*in the request path before money moves*, and emits a tamper-evident record that
doubles as dispute evidence and an EU AI Act compliance log.

It sits **above settlement** and is deliberately **never a payment institution**:
it defines, signs, verifies, logs, and refuses — a licensed PSP / settlement rail
moves the money. This keeps it outside the PSD3/PSR authorization perimeter while
filling the one layer the card-network and big-tech incumbents cannot own
neutrally.

- **Enforces** hard budgets, velocity, concurrency, counterparty allowlists, and
  retry-storm circuit breakers — *refusing* calls, not just observing them.
- **Governs** revocable, versioned, multi-principal mandates (the revocation AP2
  lacks).
- **Audits** every decision in a hash-chained, signed log exportable as a
  dispute-evidence bundle and an AI Act Art 26/86 record.
- **Rail-neutral**: x402, Open Payments (Interledger), GNU Taler, AP2-card via
  per-rail adapters over one normalized `PaymentIntent`.

See [`docs/DESIGN.md`](docs/DESIGN.md) for the full specification.

> Working name — alternatives under consideration: Warrant, Tollgate, Reins.

## Status

Design draft (2026-05-27). Not yet implemented.

## License (intended)

EUPL-1.2 (core) · Apache-2.0 (SDKs/adapters) · CC-BY-4.0 (spec).
