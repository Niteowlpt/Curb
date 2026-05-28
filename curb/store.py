"""Versioned, revocable mandate store.

OWNER: backend-core.

A mandate is identified by (mandate_id, version). Putting a mandate with a higher
version marks older versions of the same id as SUPERSEDED but keeps them readable
(an audit entry may cite the exact version that was in force at decision time).
`get` without a version returns the highest active version. Revocation is by
mandate_id and applies to all versions immediately — the PDP fails closed on it.

    # PROD: back this with a database table keyed (mandate_id, version) plus a
    # revocation list, and verify issuer_sig (Ed25519) on put. Here it is an
    # in-process dict guarded by a lock.
"""
from __future__ import annotations

import threading
from typing import Optional

from curb.models import Mandate, MandateStatus


class MandateStore:
    """In-process versioned mandate store. Thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # mandate_id -> {version: Mandate}
        self._by_id: dict[str, dict[int, Mandate]] = {}
        # mandate_id -> reason
        self._revoked: dict[str, str] = {}

    def put(self, mandate: Mandate) -> None:
        """Store a mandate version. A newer version supersedes older ones."""
        with self._lock:
            versions = self._by_id.setdefault(mandate.mandate_id, {})
            # Mark strictly-older active versions as superseded.
            for ver, existing in versions.items():
                if ver < mandate.version and existing.status == MandateStatus.ACTIVE:
                    existing.status = MandateStatus.SUPERSEDED
            versions[mandate.version] = mandate

    def get(self, mandate_id: str, version: Optional[int] = None) -> Optional[Mandate]:
        """Return a mandate.

        * version given  -> that exact version (or None if absent).
        * version omitted -> the highest version on record.

        Note: a revoked mandate is still returned here (with whatever stored
        status it has); the caller is responsible for consulting `is_revoked`
        and failing closed. This keeps the store a faithful record and puts the
        fail-closed policy in one place (the PDP).
        """
        with self._lock:
            versions = self._by_id.get(mandate_id)
            if not versions:
                return None
            if version is not None:
                return versions.get(version)
            top = max(versions)
            return versions[top]

    def revoke(self, mandate_id: str, reason: str) -> None:
        """Revoke every version of a mandate, effective immediately."""
        with self._lock:
            self._revoked[mandate_id] = reason
            for m in self._by_id.get(mandate_id, {}).values():
                m.status = MandateStatus.REVOKED

    def is_revoked(self, mandate_id: str) -> bool:
        with self._lock:
            return mandate_id in self._revoked

    def revocation_reason(self, mandate_id: str) -> Optional[str]:
        with self._lock:
            return self._revoked.get(mandate_id)
