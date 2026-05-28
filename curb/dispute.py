"""Dispute-evidence export.

OWNER: backend-audit.

``export(intent_id, log, mandates) -> dict`` assembles the full, independently
verifiable story of one payment into a single signed JSON bundle:

  * the **mandate** that authorized it (scope / principal / agent / version),
  * the **payment intent**,
  * the **decision** (verdict + rule_path),
  * the **outcome** (settled / failed / refused) and the rail **settlement_ref**
    — Curb never holds funds, so this is the pointer to the actual movement,
  * a **hash-chain inclusion proof**: the entry's seq/prev_hash/entry_hash plus
    the run of subsequent entry hashes up to a signed checkpoint head, so a third
    party can recompute the chain forward and confirm the entry is committed
    under a signature they can check with the published public key.

The bundle is itself Ed25519-signed (same key as the log checkpoints) so the
export cannot be edited after the fact.

PDF rendering is intentionally skipped for the MVP. # PROD: render to a sealed
PDF/A with the JSON embedded as an attachment for regulators.
"""
from __future__ import annotations

from typing import Optional

from curb.audit import AuditLog, canonical_json
from curb.models import AuditEntry, Mandate
from curb.verifier import MandateSource, _resolve_mandate


class DisputeError(Exception):
    pass


def _find_entry(log: AuditLog, intent_id: str) -> AuditEntry:
    # Most recent entry for the intent (an intent yields exactly one audit append
    # in the EnforcementPoint, but we tolerate more and take the latest).
    matches = [e for e in log.entries if e.intent.intent_id == intent_id]
    if not matches:
        raise DisputeError(f"no audit entry for intent {intent_id!r}")
    return matches[-1]


def _inclusion_proof(log: AuditLog, entry: AuditEntry) -> dict:
    """Forward proof: hashes from `entry` up to the head, plus the signing
    checkpoint that commits to that head (if any).

    A verifier starts from {seq, prev_hash, entry_hash}, then for each step
    re-links prev_hash==previous entry_hash up to head_hash, and checks the
    checkpoint signature over head_hash.
    """
    chain_after = [
        {"seq": e.seq, "prev_hash": e.prev_hash, "entry_hash": e.entry_hash}
        for e in log.entries
        if e.seq > entry.seq
    ]
    cp = log.latest_checkpoint
    proof = {
        "entry": {
            "seq": entry.seq,
            "prev_hash": entry.prev_hash,
            "entry_hash": entry.entry_hash,
        },
        "chain_after": chain_after,
        "head_seq": log.head_seq,
        "head_hash": log.head_hash,
        "checkpoint": cp.to_dict() if cp else None,
    }
    return proof


def export(intent_id: str, log: AuditLog, mandates: MandateSource = None) -> dict:
    """Build the signed dispute bundle for `intent_id`."""
    entry = _find_entry(log, intent_id)

    mandate: Optional[Mandate] = _resolve_mandate(
        mandates, entry.intent.mandate_id, entry.intent.mandate_version
    )

    body = {
        "kind": "curb.dispute_bundle.v1",
        "intent_id": intent_id,
        "mandate": _mandate_view(mandate),
        "intent": entry.intent.model_dump(mode="json"),
        "decision": entry.decision.model_dump(mode="json"),
        "outcome": entry.outcome.model_dump(mode="json"),
        "settlement_ref": entry.outcome.settlement_ref,
        "inclusion_proof": _inclusion_proof(log, entry),
        "pubkey": log.pubkey_hex,
    }

    # Sign the canonical body so the bundle is self-authenticating.
    message = canonical_json(body).encode("utf-8")
    sig = log.key.sign(message).hex()

    return {"body": body, "sig": sig, "pubkey": log.pubkey_hex}


def _mandate_view(m: Optional[Mandate]) -> Optional[dict]:
    """The mandate fields relevant to a dispute (scope/principal/agent/version)."""
    if m is None:
        return None
    return {
        "mandate_id": m.mandate_id,
        "version": m.version,
        "principal_id": m.principal_id,
        "subject_agent_id": m.subject_agent_id,
        "status": m.status.value,
        "issued_at": m.issued_at.isoformat(),
        "not_before": m.not_before.isoformat(),
        "expires_at": m.expires_at.isoformat(),
        "scope": m.scope.model_dump(mode="json"),
        "parents": list(m.parents),
    }
