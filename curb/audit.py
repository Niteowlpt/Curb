"""Tamper-evident audit log — hash-chained, Ed25519-checkpointed.

OWNER: backend-audit.

Every payment decision (intent + decision + outcome) is appended as an
``AuditEntry``. Each entry carries:

  * ``seq``       — monotonic position in the chain (0-based)
  * ``prev_hash`` — ``entry_hash`` of the predecessor ("" for the genesis entry)
  * ``entry_hash``= sha256(prev_hash + canonical_json(entry_without_hash))

Because every hash folds in the previous hash, you cannot alter, reorder, insert
or drop an entry without breaking every hash downstream. A *checkpoint* signs the
current head hash with an Ed25519 key, so even a full-chain rewrite is detectable
by anyone holding the public key.

This module is consumed by ``rails.EnforcementPoint`` via the ``AuditSink``
protocol (``curb.pdp.AuditSink``): ``append(intent, decision, outcome) -> AuditEntry``.

Storage is a JSONL file (zero infra). Each line is one persisted record; the last
record may be a checkpoint object instead of an entry.

# PROD: swap JSONL for an append-only transparency log (Trillian/Tessera) with a
#       Merkle tree and gossiped checkpoints; key lives in an HSM/KMS, not on disk.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from typing import Any, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from curb.models import AuditEntry, Decision, Outcome, PaymentIntent

# --- canonical serialization ----------------------------------------------
#
# The hash must be reproducible by the verifier from the persisted entry alone,
# so serialization is fully deterministic:
#   * keys sorted
#   * no insignificant whitespace
#   * datetimes -> RFC3339 UTC strings (model_dump gives datetime objects)
#   * money already integer minor units (no floats anywhere)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        # Deterministic, timezone-explicit. isoformat on an aware datetime is stable.
        return obj.isoformat()
    raise TypeError(f"cannot canonicalize {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Deterministic JSON string. `obj` may be a dict or a pydantic model."""
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump(mode="python")
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    )


def entry_payload(entry: AuditEntry) -> dict:
    """The hashed view of an entry: everything EXCEPT entry_hash itself."""
    d = entry.model_dump(mode="python")
    d.pop("entry_hash", None)
    return d


def compute_entry_hash(prev_hash: str, entry: AuditEntry) -> str:
    """entry_hash = sha256(prev_hash + canonical_json(entry_without_hash))."""
    material = prev_hash + canonical_json(entry_payload(entry))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


# --- checkpoint ------------------------------------------------------------


class Checkpoint:
    """A signed assertion: 'at seq H the chain head hash was X'.

    Serialized form (dict): {kind, head_seq, head_hash, sig (hex), pubkey (hex)}.
    """

    KIND = "checkpoint"

    def __init__(self, head_seq: int, head_hash: str, sig: str, pubkey: str) -> None:
        self.head_seq = head_seq
        self.head_hash = head_hash
        self.sig = sig
        self.pubkey = pubkey

    def to_dict(self) -> dict:
        return {
            "kind": self.KIND,
            "head_seq": self.head_seq,
            "head_hash": self.head_hash,
            "sig": self.sig,
            "pubkey": self.pubkey,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Checkpoint":
        return cls(d["head_seq"], d["head_hash"], d["sig"], d["pubkey"])

    def signed_message(self) -> bytes:
        """The exact bytes that were signed — head_seq + head_hash, canonical."""
        return canonical_json({"head_seq": self.head_seq, "head_hash": self.head_hash}).encode(
            "utf-8"
        )

    def verify(self) -> bool:
        try:
            pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(self.pubkey))
            pub.verify(bytes.fromhex(self.sig), self.signed_message())
            return True
        except (InvalidSignature, ValueError):
            return False


# --- key management --------------------------------------------------------
#
# MVP: a persistent Ed25519 keypair stored next to the log (`<log>.key`, hex
# raw private bytes). Generated on first use.
# PROD: key never touches disk — sign via KMS/HSM; publish only the public key.


def _key_path_for(log_path: str) -> str:
    return log_path + ".key"


def load_or_create_key(log_path: str) -> Ed25519PrivateKey:
    kp = _key_path_for(log_path)
    if os.path.exists(kp):
        with open(kp, "r", encoding="utf-8") as fh:
            raw = bytes.fromhex(fh.read().strip())
        return Ed25519PrivateKey.from_private_bytes(raw)
    key = Ed25519PrivateKey.generate()
    raw = key.private_bytes_raw()
    with open(kp, "w", encoding="utf-8") as fh:
        fh.write(raw.hex())
    return key


# --- the log ---------------------------------------------------------------

GENESIS_PREV_HASH = ""  # the empty string is the prev_hash of seq 0


class AuditLog:
    """Append-only, hash-chained audit log persisted to JSONL.

    Implements the ``curb.pdp.AuditSink`` protocol: ``append(intent, decision,
    outcome) -> AuditEntry``.

    A line in the file is either an entry record ``{"kind": "entry", ...}`` or a
    checkpoint ``{"kind": "checkpoint", ...}``. Loading rebuilds the in-memory
    chain (entries) and the latest checkpoint.
    """

    def __init__(self, path: str, *, sign: bool = True) -> None:
        self.path = path
        self.sign = sign
        self.entries: list[AuditEntry] = []
        self.checkpoints: list[Checkpoint] = []
        self._key: Optional[Ed25519PrivateKey] = None
        if os.path.exists(path):
            self._load()

    # -- key (lazy) --
    @property
    def key(self) -> Ed25519PrivateKey:
        if self._key is None:
            self._key = load_or_create_key(self.path)
        return self._key

    @property
    def pubkey_hex(self) -> str:
        return self.key.public_key().public_bytes_raw().hex()

    # -- chain head --
    @property
    def head_hash(self) -> str:
        return self.entries[-1].entry_hash if self.entries else GENESIS_PREV_HASH

    @property
    def head_seq(self) -> int:
        return self.entries[-1].seq if self.entries else -1

    # -- append (AuditSink protocol) --
    def append(
        self, intent: PaymentIntent, decision: Decision, outcome: Outcome
    ) -> AuditEntry:
        seq = self.head_seq + 1
        prev_hash = self.head_hash
        entry = AuditEntry(
            seq=seq,
            prev_hash=prev_hash,
            intent=intent,
            decision=decision,
            outcome=outcome,
        )
        entry.entry_hash = compute_entry_hash(prev_hash, entry)
        self.entries.append(entry)
        self._persist_record({"kind": "entry", **entry.model_dump(mode="json")})
        return entry

    # -- checkpoint --
    def checkpoint(self) -> Checkpoint:
        """Sign the current head and persist a checkpoint record."""
        cp = self._make_checkpoint()
        self.checkpoints.append(cp)
        self._persist_record(cp.to_dict())
        return cp

    def _make_checkpoint(self) -> Checkpoint:
        cp = Checkpoint(
            head_seq=self.head_seq,
            head_hash=self.head_hash,
            sig="",  # filled below
            pubkey=self.pubkey_hex,
        )
        cp.sig = self.key.sign(cp.signed_message()).hex()
        return cp

    @property
    def latest_checkpoint(self) -> Optional[Checkpoint]:
        return self.checkpoints[-1] if self.checkpoints else None

    # -- persistence --
    def _persist_record(self, record: dict) -> None:
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")

    def _load(self) -> None:
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                kind = rec.get("kind")
                if kind == "checkpoint":
                    self.checkpoints.append(Checkpoint.from_dict(rec))
                else:  # default/legacy: treat as an entry
                    rec.pop("kind", None)
                    self.entries.append(AuditEntry(**rec))
