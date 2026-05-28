"""Audit-chain verifier.

OWNER: backend-audit.

``Verifier.verify(log) -> (ok, errors)`` independently re-derives the entire
hash chain from the persisted entries, confirms the prev-hash linkage, verifies
every Ed25519 checkpoint signature, and (when a mandate source is supplied)
checks that each recorded decision is *consistent with the scope of the mandate
it cited*. The last check is what makes the trail useful in a dispute: it proves
the engine could not have rubber-stamped a payment that the mandate forbade.

The mandate source can be:
  * an object exposing ``.get(mandate_id, version) -> Mandate | None`` (the
    backend-core ``MandateStore`` satisfies this), or
  * a plain callable ``(mandate_id, version) -> Mandate | None``, or
  * ``None`` to skip the scope-consistency check (chain integrity still runs).
"""
from __future__ import annotations

import fnmatch
from typing import Callable, Optional, Protocol, Union, runtime_checkable

from curb.audit import GENESIS_PREV_HASH, AuditLog, Checkpoint, compute_entry_hash
from curb.models import AuditEntry, Mandate, MandateStatus, Verdict


@runtime_checkable
class MandateLookup(Protocol):
    def get(self, mandate_id: str, version: Optional[int] = None): ...


MandateSource = Union[MandateLookup, Callable[..., Optional[Mandate]], None]


def _resolve_mandate(src: MandateSource, mandate_id: str, version: int) -> Optional[Mandate]:
    if src is None:
        return None
    if isinstance(src, MandateLookup):
        return src.get(mandate_id, version)
    if callable(src):
        return src(mandate_id, version)
    return None


class Verifier:
    """Stateless verifier; re-derives a chain and reports every problem found."""

    def verify(self, log: AuditLog, mandates: MandateSource = None) -> tuple[bool, list[str]]:
        errors: list[str] = []
        self._check_chain(log, errors)
        self._check_checkpoints(log, errors)
        if mandates is not None:
            self._check_scope_consistency(log, mandates, errors)
        return (len(errors) == 0, errors)

    # -- hash chain integrity --
    def _check_chain(self, log: AuditLog, errors: list[str]) -> None:
        prev_hash = GENESIS_PREV_HASH
        for i, entry in enumerate(log.entries):
            if entry.seq != i:
                errors.append(f"entry[{i}]: seq mismatch (expected {i}, got {entry.seq})")
            if entry.prev_hash != prev_hash:
                errors.append(
                    f"entry[{entry.seq}]: prev_hash broken "
                    f"(expected {prev_hash[:12]}…, got {entry.prev_hash[:12]}…)"
                )
            recomputed = compute_entry_hash(entry.prev_hash, entry)
            if entry.entry_hash != recomputed:
                errors.append(
                    f"entry[{entry.seq}]: entry_hash tampered "
                    f"(stored {str(entry.entry_hash)[:12]}…, recomputed {recomputed[:12]}…)"
                )
                prev_hash = recomputed  # keep deriving so downstream errors are real
            else:
                prev_hash = entry.entry_hash

    # -- checkpoint signatures --
    def _check_checkpoints(self, log: AuditLog, errors: list[str]) -> None:
        by_seq = {e.seq: e for e in log.entries}
        for cp in log.checkpoints:
            if not cp.verify():
                errors.append(f"checkpoint(seq={cp.head_seq}): bad Ed25519 signature")
                continue
            # signature is valid — does it commit to the chain we actually hold?
            if cp.head_seq == -1:
                actual = GENESIS_PREV_HASH
            else:
                e = by_seq.get(cp.head_seq)
                if e is None:
                    errors.append(
                        f"checkpoint(seq={cp.head_seq}): signs a head not present in the log"
                    )
                    continue
                actual = e.entry_hash
            if cp.head_hash != actual:
                errors.append(
                    f"checkpoint(seq={cp.head_seq}): signed head_hash "
                    f"{cp.head_hash[:12]}… ≠ chain head {str(actual)[:12]}… "
                    "(chain was rewritten after signing)"
                )

    # -- decision ⟷ mandate scope consistency --
    def _check_scope_consistency(
        self, log: AuditLog, mandates: MandateSource, errors: list[str]
    ) -> None:
        for entry in log.entries:
            problems = self._decision_violates_mandate(entry, mandates)
            for p in problems:
                errors.append(f"entry[{entry.seq}]: {p}")

    def _decision_violates_mandate(
        self, entry: AuditEntry, mandates: MandateSource
    ) -> list[str]:
        """Sanity-check a recorded decision against the cited mandate.

        We do NOT re-run the full policy engine (that's backend-core's job and
        needs live ledger state). We check the *invariants a correct decision
        must satisfy* given the mandate alone — the ones a tamperer would have
        to violate to forge an approval:

          * ALLOW must cite an existing, in-window, active mandate on a rail the
            mandate permits, for a non-denied counterparty, within per_tx_max.
        """
        intent = entry.intent
        decision = entry.decision
        out: list[str] = []

        m = _resolve_mandate(mandates, intent.mandate_id, intent.mandate_version)

        if m is None:
            if decision.verdict == Verdict.ALLOW:
                out.append(
                    f"ALLOW cites mandate {intent.mandate_id} v{intent.mandate_version} "
                    "which the mandate source cannot produce"
                )
            return out

        # Only ALLOW decisions assert "this payment was permitted". DENY/STEP_UP
        # need no scope justification (they refused), so we don't flag them.
        if decision.verdict != Verdict.ALLOW:
            return out

        scope = m.scope

        if m.status != MandateStatus.ACTIVE:
            out.append(f"ALLOW under non-active mandate (status={m.status.value})")

        if intent.timestamp < m.not_before:
            out.append("ALLOW before mandate not_before")
        if intent.timestamp > m.expires_at:
            out.append("ALLOW after mandate expiry")

        if intent.rail not in scope.rails:
            out.append(f"ALLOW on rail {intent.rail!r} not in mandate scope {scope.rails}")

        if scope.per_tx_max is not None:
            if intent.amount.currency != scope.per_tx_max.currency:
                out.append(
                    f"ALLOW currency {intent.amount.currency} ≠ "
                    f"per_tx_max currency {scope.per_tx_max.currency}"
                )
            elif intent.amount.minor > scope.per_tx_max.minor:
                out.append(
                    f"ALLOW amount {intent.amount.minor} > per_tx_max {scope.per_tx_max.minor}"
                )

        if not self._counterparty_allowed(scope, intent.counterparty_id):
            out.append(
                f"ALLOW to counterparty {intent.counterparty_id!r} excluded by mandate scope"
            )

        return out

    @staticmethod
    def _counterparty_allowed(scope, counterparty_id: str) -> bool:
        cp = scope.counterparties
        matched = counterparty_id in cp.ids or any(
            fnmatch.fnmatch(counterparty_id, pat) for pat in cp.patterns
        )
        if cp.mode == "deny":
            # deny-list: blocked only if it matches
            return not matched
        # allow-list: an empty list means "no restriction"; otherwise must match
        if not cp.ids and not cp.patterns:
            return True
        return matched
