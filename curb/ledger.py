"""Two-phase budget ledger — the novel core of Curb.

OWNER: backend-core.

The wedge is a **reserve → commit / release** budget primitive, like a payment
authorization hold but for *policy budgets*. A spend is never debited at decision
time; it is first **held** (reserve), then either **committed** (hold → spent,
once the rail confirms settlement) or **released** (hold → returned, on failure).
This gives us:

  * No double-debit: a released hold is fully returned exactly once.
  * Idempotent commit: settling the same intent twice does not debit twice.
  * Correct budgets under concurrency: holds count against the cap *immediately*,
    so two simultaneous reserves cannot both pass a cap that only fits one.
  * Auto-expiry: a hold that is never committed/released expires and frees budget,
    so a crashed agent cannot strand budget forever.

Everything here is integer minor units (`curb.models.Money`). Never floats.

Storage is in-process (dicts) guarded by a single re-entrant lock. That is enough
for the single-process MVP and is provably correct under threads.

    # PROD: replace the in-process lock + dicts with Redis + a Lua script that
    # does the read-modify-write of all caps + holds atomically server-side
    # (single round-trip, survives multi-instance PDPs). Auto-expiry becomes a
    # Redis key TTL on each hold. The math below is identical.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from curb.models import (
    Money,
    PaymentIntent,
    Reservation,
    Scope,
    Window,
    new_id,
    utcnow,
)

# How long a hold lives before auto-expiry frees its budget. The enforcement
# point commits/releases within milliseconds in practice; this only protects
# against a crashed caller stranding budget.
DEFAULT_HOLD_TTL_SECONDS = 120

# Retry-storm circuit breaker defaults.
BREAKER_MAX_FAILURES = 3          # failed settlements per (agent, counterparty)...
BREAKER_WINDOW_SECONDS = 60       # ...within this window opens the circuit
BREAKER_OPEN_SECONDS = 30         # how long the circuit stays open (backoff)


@dataclass
class ReservationResult:
    """Outcome of Ledger.reserve()."""

    ok: bool
    reservation: Optional[Reservation] = None
    reason: str = ""


def _window_start(window: Window, now: datetime) -> Optional[datetime]:
    """Lower bound of the rolling/calendar window, or None for TOTAL/PER_RUN
    (which have no time bound — they accumulate over the mandate's whole life)."""
    if window == Window.PER_HOUR:
        return now - timedelta(hours=1)
    if window == Window.PER_DAY:
        return now - timedelta(days=1)
    # TOTAL and PER_RUN are not time-bounded here.
    return None


class Ledger:
    """In-process two-phase budget ledger. All public ops are atomic."""

    def __init__(self, hold_ttl_seconds: int = DEFAULT_HOLD_TTL_SECONDS) -> None:
        self._lock = threading.RLock()
        self._hold_ttl = hold_ttl_seconds
        # reservation_id -> Reservation (state held/committed/released/expired)
        self._reservations: dict[str, Reservation] = {}
        # idempotency: intent_id -> reservation_id of the COMMITTED spend.
        self._committed_by_intent: dict[str, str] = {}
        # ledger of every reservation's context for budget/velocity math:
        # reservation_id -> dict(mandate_id, agent_id, counterparty_id, run_id,
        #                        currency, minor, created_at)
        self._meta: dict[str, dict] = {}
        # circuit breaker: (agent_id, counterparty_id) -> list[datetime] failures,
        # and an "open until" timestamp.
        self._failures: dict[tuple[str, str], list[datetime]] = {}
        self._open_until: dict[tuple[str, str], datetime] = {}
        # Reservations whose settlement outcome was already recorded against the
        # breaker, so a reservation's outcome counts exactly once even if both
        # PDP.commit/release and any other caller report it. A reservation
        # settles at most once.
        # PROD: this set grows unbounded over the ledger's lifetime. In a long-
        # running process give it a TTL / LRU bound (e.g. evict alongside the
        # reservation's auto-expiry), or drop it once the breaker feed has a
        # single guaranteed caller. Fine as-is for the MVP's bounded runs.
        self._settlement_recorded: set[str] = set()

    # -- internal helpers (call only while holding self._lock) --------------

    def _expire_stale(self, now: datetime) -> None:
        """Move any held reservation past its TTL to 'expired' so it stops
        counting against budgets/velocity/concurrency."""
        for rid, rsv in self._reservations.items():
            if rsv.state == "held" and rsv.expires_at <= now:
                rsv.state = "expired"

    def _active_holds_and_spends(self, mandate_id: str):
        """Yield (reservation, meta) for every reservation against `mandate_id`
        that still counts toward budgets: state in {held, committed}.

        Expired and released reservations do NOT count.
        """
        for rid, rsv in self._reservations.items():
            if rsv.mandate_id != mandate_id:
                continue
            if rsv.state in ("held", "committed"):
                yield rsv, self._meta[rid]

    def _consumed_in_window(
        self,
        mandate_id: str,
        currency: str,
        window: Window,
        run_id: Optional[str],
        now: datetime,
    ) -> int:
        """Sum of minor units consumed (held + committed) against a window."""
        start = _window_start(window, now)
        total = 0
        for rsv, meta in self._active_holds_and_spends(mandate_id):
            if meta["currency"] != currency:
                continue
            if window == Window.PER_RUN:
                # only count spends in the same run
                if run_id is None or meta.get("run_id") != run_id:
                    continue
            if start is not None and meta["created_at"] < start:
                continue
            total += meta["minor"]
        return total

    def _velocity_count_in_window(
        self, mandate_id: str, window_seconds: int, now: datetime
    ) -> int:
        start = now - timedelta(seconds=window_seconds)
        count = 0
        for rsv, meta in self._active_holds_and_spends(mandate_id):
            if meta["created_at"] >= start:
                count += 1
        return count

    def _concurrency_count(self, mandate_id: str) -> int:
        """Number of in-flight (still held) reservations for this mandate."""
        count = 0
        for rid, rsv in self._reservations.items():
            if rsv.mandate_id == mandate_id and rsv.state == "held":
                count += 1
        return count

    # -- circuit breaker ----------------------------------------------------

    def breaker_is_open(self, agent_id: str, counterparty_id: str) -> bool:
        """True if the retry-storm circuit is currently open for this pair."""
        with self._lock:
            now = utcnow()
            key = (agent_id, counterparty_id)
            until = self._open_until.get(key)
            if until is None:
                return False
            if until <= now:
                # backoff elapsed — close and reset failure history
                del self._open_until[key]
                self._failures.pop(key, None)
                return False
            return True

    def record_settlement_failure(self, agent_id: str, counterparty_id: str) -> bool:
        """Record a failed settlement. Returns True if this opened the circuit.

        Opens after BREAKER_MAX_FAILURES failures within BREAKER_WINDOW_SECONDS.
        """
        with self._lock:
            now = utcnow()
            key = (agent_id, counterparty_id)
            start = now - timedelta(seconds=BREAKER_WINDOW_SECONDS)
            fails = [t for t in self._failures.get(key, []) if t >= start]
            fails.append(now)
            self._failures[key] = fails
            if len(fails) >= BREAKER_MAX_FAILURES:
                self._open_until[key] = now + timedelta(seconds=BREAKER_OPEN_SECONDS)
                return True
            return False

    def record_settlement_success(self, agent_id: str, counterparty_id: str) -> None:
        """A success clears the failure streak for this pair."""
        with self._lock:
            key = (agent_id, counterparty_id)
            self._failures.pop(key, None)
            self._open_until.pop(key, None)

    def _pair_for(self, reservation_id: str) -> Optional[tuple[str, str]]:
        """Resolve (agent_id, counterparty_id) for a reservation from _meta."""
        meta = self._meta.get(reservation_id)
        if meta is None:
            return None
        return meta["agent_id"], meta["counterparty_id"]

    def record_settlement_failure_for(self, reservation_id: str) -> bool:
        """Breaker feed keyed by reservation_id — the only id commit/release hold.

        Resolves (agent, counterparty) from _meta, then records a failure. This
        is the seam that lets the breaker live entirely inside core: the PDP's
        release() calls this, so the breaker is driven without the rails layer
        reaching into the ledger (which would double-count). Idempotent per
        reservation (a reservation settles at most once); no-op if unknown.
        """
        with self._lock:
            if reservation_id in self._settlement_recorded:
                return False
            pair = self._pair_for(reservation_id)
            if pair is None:
                return False
            self._settlement_recorded.add(reservation_id)
        return self.record_settlement_failure(*pair)

    def record_settlement_success_for(self, reservation_id: str) -> None:
        """Breaker feed (success) keyed by reservation_id. Idempotent per
        reservation. Driven by PDP.commit(). See record_settlement_failure_for."""
        with self._lock:
            if reservation_id in self._settlement_recorded:
                return
            pair = self._pair_for(reservation_id)
            if pair is None:
                return
            self._settlement_recorded.add(reservation_id)
        self.record_settlement_success(*pair)

    # -- two-phase primitive ------------------------------------------------

    def reserve(self, intent: PaymentIntent, scope: Scope) -> ReservationResult:
        """Phase 1: place a budget HOLD for `intent` if every cap permits it.

        Atomic: holds are written inside the lock, so two concurrent reserves
        cannot both pass a cap that only fits one. Returns ReservationResult.
        """
        with self._lock:
            now = utcnow()
            self._expire_stale(now)

            amount: Money = intent.amount
            cur = amount.currency
            add = amount.minor

            if add <= 0:
                return ReservationResult(False, None, "non_positive_amount")

            # Cumulative budgets (total / day / hour / run).
            for cap in scope.budgets:
                if cap.cap.currency != cur:
                    # A cap in another currency does not constrain this spend.
                    # (Cross-currency budgets are out of scope for the MVP.)
                    continue
                consumed = self._consumed_in_window(
                    intent.mandate_id, cur, cap.window, intent.run_id, now
                )
                if consumed + add > cap.cap.minor:
                    return ReservationResult(
                        False,
                        None,
                        f"budget_exceeded:{cap.window.value}:"
                        f"{consumed + add}>{cap.cap.minor}",
                    )

            # Velocity: max N reservations per rolling window.
            if scope.velocity_max_count is not None:
                count = self._velocity_count_in_window(
                    intent.mandate_id, scope.velocity_window_seconds, now
                )
                if count + 1 > scope.velocity_max_count:
                    return ReservationResult(
                        False, None, f"velocity_exceeded:{count + 1}>{scope.velocity_max_count}"
                    )

            # Concurrency: max in-flight holds.
            if scope.concurrency_max is not None:
                inflight = self._concurrency_count(intent.mandate_id)
                if inflight + 1 > scope.concurrency_max:
                    return ReservationResult(
                        False, None, f"concurrency_exceeded:{inflight + 1}>{scope.concurrency_max}"
                    )

            # All caps satisfied — write the hold.
            rsv = Reservation(
                reservation_id=new_id("rsv"),
                intent_id=intent.intent_id,
                mandate_id=intent.mandate_id,
                amount=amount,
                created_at=now,
                expires_at=now + timedelta(seconds=self._hold_ttl),
                state="held",
            )
            self._reservations[rsv.reservation_id] = rsv
            self._meta[rsv.reservation_id] = {
                "mandate_id": intent.mandate_id,
                "agent_id": intent.agent_id,
                "counterparty_id": intent.counterparty_id,
                "run_id": intent.run_id,
                "currency": cur,
                "minor": add,
                "created_at": now,
                "intent_id": intent.intent_id,
            }
            return ReservationResult(True, rsv, "reserved")

    def commit(self, reservation_id: str, settlement_ref: str) -> None:
        """Phase 2a: a HELD reservation becomes COMMITTED (spent).

        Idempotent on the underlying intent: committing the same intent twice
        (e.g. a retried settlement) does not debit twice. A second commit of an
        already-committed reservation is a no-op.
        """
        with self._lock:
            rsv = self._reservations.get(reservation_id)
            if rsv is None:
                raise KeyError(f"unknown reservation {reservation_id}")

            if rsv.state == "committed":
                return  # idempotent: already spent

            if rsv.state == "released":
                raise ValueError(f"cannot commit a released reservation {reservation_id}")
            if rsv.state == "expired":
                raise ValueError(f"cannot commit an expired reservation {reservation_id}")

            # Idempotency by intent: if this intent already committed via another
            # reservation, do not create a second debit — release this hold instead.
            prior = self._committed_by_intent.get(rsv.intent_id)
            if prior is not None and prior != reservation_id:
                rsv.state = "released"
                return

            rsv.state = "committed"
            self._committed_by_intent[rsv.intent_id] = reservation_id

    def release(self, reservation_id: str) -> None:
        """Phase 2b: a HELD reservation becomes RELEASED — budget fully returned.

        Releasing is safe to call once. A released hold no longer counts toward
        any budget/velocity/concurrency, and cannot be double-debited.
        """
        with self._lock:
            rsv = self._reservations.get(reservation_id)
            if rsv is None:
                raise KeyError(f"unknown reservation {reservation_id}")

            if rsv.state == "released":
                return  # idempotent
            if rsv.state == "committed":
                raise ValueError(
                    f"cannot release an already-committed reservation {reservation_id}"
                )
            # held or expired -> released (returns budget)
            rsv.state = "released"

    # -- introspection (for tests / verifier / demo) ------------------------

    def get(self, reservation_id: str) -> Optional[Reservation]:
        with self._lock:
            return self._reservations.get(reservation_id)

    def consumed(
        self,
        mandate_id: str,
        currency: str,
        window: Window = Window.TOTAL,
        run_id: Optional[str] = None,
    ) -> int:
        """Minor units consumed (held + committed) against a window. For tests."""
        with self._lock:
            return self._consumed_in_window(mandate_id, currency, window, run_id, utcnow())

    def held_reservations(self) -> list[Reservation]:
        """All reservations currently in state 'held' (after auto-expiring any
        whose TTL has passed). For tests, demos, and operational inspection.

        Returns a snapshot list; the list itself can be mutated freely, but
        mutating the returned Reservation objects is not supported.
        """
        with self._lock:
            self._expire_stale(utcnow())
            return [rsv for rsv in self._reservations.values() if rsv.state == "held"]
