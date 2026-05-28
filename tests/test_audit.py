"""Tests for the audit chain, verifier, dispute export, and CLI (backend-audit).

Self-contained: builds AuditEntry inputs directly (no dependency on backend-core
or backend-rails), so these run standalone.
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta

import pytest

from curb.audit import AuditLog, canonical_json, compute_entry_hash
from curb.dispute import DisputeError, export
from curb.models import (
    BudgetCap,
    CounterpartyRule,
    Decision,
    Mandate,
    Money,
    Outcome,
    PaymentIntent,
    Scope,
    Verdict,
    Window,
    utcnow,
)
from curb.verifier import Verifier


# --- fixtures / builders ---------------------------------------------------


def make_mandate(**over) -> Mandate:
    base = dict(
        principal_id="prin_alice",
        subject_agent_id="agent_bob",
        expires_at=utcnow() + timedelta(days=1),
        scope=Scope(
            rails=["x402"],
            per_tx_max=Money(currency="USDC", minor=5_000_000),  # 5 USDC
            budgets=[BudgetCap(window=Window.TOTAL, cap=Money(currency="USDC", minor=50_000_000))],
            counterparties=CounterpartyRule(mode="allow", ids=["cp_api"], patterns=["svc_*"]),
        ),
    )
    base.update(over)
    return Mandate(**base)


def make_intent(mandate: Mandate, **over) -> PaymentIntent:
    base = dict(
        agent_id=mandate.subject_agent_id,
        principal_id=mandate.principal_id,
        mandate_id=mandate.mandate_id,
        mandate_version=mandate.version,
        rail="x402",
        amount=Money(currency="USDC", minor=1_000_000),  # 1 USDC
        counterparty_id="cp_api",
    )
    base.update(over)
    return PaymentIntent(**base)


def allow(intent: PaymentIntent, ref="set_1") -> tuple[Decision, Outcome]:
    return (
        Decision(intent_id=intent.intent_id, verdict=Verdict.ALLOW, reason="ok", reservation_id="rsv_1"),
        Outcome(state="settled", settlement_ref=ref),
    )


def deny(intent: PaymentIntent) -> tuple[Decision, Outcome]:
    return (
        Decision(intent_id=intent.intent_id, verdict=Verdict.DENY, reason="over per_tx_max"),
        Outcome(state="refused"),
    )


class DictMandates:
    """Minimal MandateStore-compatible lookup for tests."""

    def __init__(self, *mandates: Mandate):
        self._d = {(m.mandate_id, m.version): m for m in mandates}

    def get(self, mandate_id, version=None):
        if version is not None:
            return self._d.get((mandate_id, version))
        # latest version
        cands = [m for (mid, _), m in self._d.items() if mid == mandate_id]
        return max(cands, key=lambda m: m.version) if cands else None


# --- canonicalization ------------------------------------------------------


def test_canonical_json_is_deterministic_and_sorted():
    a = canonical_json({"b": 1, "a": 2})
    b = canonical_json({"a": 2, "b": 1})
    assert a == b == '{"a":2,"b":1}'


def test_canonical_json_handles_datetimes_and_models():
    m = make_mandate()
    s1 = canonical_json(m)
    s2 = canonical_json(m)
    assert s1 == s2
    json.loads(s1)  # valid JSON


# --- chain integrity -------------------------------------------------------


def test_chain_builds_and_verifies(tmp_path):
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    for i in range(3):
        intent = make_intent(mnd)
        d, o = allow(intent, ref=f"set_{i}")
        log.append(intent, d, o)
    log.checkpoint()

    assert [e.seq for e in log.entries] == [0, 1, 2]
    assert log.entries[0].prev_hash == ""
    assert log.entries[1].prev_hash == log.entries[0].entry_hash
    assert log.entries[2].prev_hash == log.entries[1].entry_hash

    ok, errors = Verifier().verify(log, DictMandates(mnd))
    assert ok, errors


def test_entry_hash_matches_formula(tmp_path):
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    intent = make_intent(mnd)
    d, o = allow(intent)
    e = log.append(intent, d, o)
    assert e.entry_hash == compute_entry_hash("", e)


def test_persist_and_reload_roundtrip(tmp_path):
    p = str(tmp_path / "audit.jsonl")
    mnd = make_mandate()
    log = AuditLog(p)
    intents = []
    for i in range(2):
        intent = make_intent(mnd)
        intents.append(intent)
        d, o = allow(intent, ref=f"r_{i}")
        log.append(intent, d, o)
    log.checkpoint()

    reloaded = AuditLog(p, sign=False)
    assert len(reloaded.entries) == 2
    assert len(reloaded.checkpoints) == 1
    assert reloaded.entries[0].entry_hash == log.entries[0].entry_hash
    ok, errors = Verifier().verify(reloaded, DictMandates(mnd))
    assert ok, errors


# --- tamper detection ------------------------------------------------------


def test_tampered_amount_breaks_chain(tmp_path):
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    for i in range(3):
        intent = make_intent(mnd)
        d, o = allow(intent, ref=f"s_{i}")
        log.append(intent, d, o)

    # Forge the amount on entry 1 without recomputing the hash.
    log.entries[1].intent.amount = Money(currency="USDC", minor=999_000_000)
    ok, errors = Verifier().verify(log, DictMandates(mnd))
    assert not ok
    assert any("entry_hash tampered" in e for e in errors)


def test_reorder_breaks_prev_linkage(tmp_path):
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    for i in range(3):
        intent = make_intent(mnd)
        d, o = allow(intent, ref=f"s_{i}")
        log.append(intent, d, o)
    log.entries[1], log.entries[2] = log.entries[2], log.entries[1]
    ok, errors = Verifier().verify(log)
    assert not ok
    assert any("seq mismatch" in e or "prev_hash broken" in e for e in errors)


def test_dropped_entry_detected_by_checkpoint(tmp_path):
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    for i in range(3):
        intent = make_intent(mnd)
        d, o = allow(intent, ref=f"s_{i}")
        log.append(intent, d, o)
    log.checkpoint()  # signs head at seq 2
    # Drop the last entry — checkpoint still claims head_seq=2.
    log.entries.pop()
    ok, errors = Verifier().verify(log)
    assert not ok
    assert any("checkpoint" in e for e in errors)


def test_forged_checkpoint_signature_rejected(tmp_path):
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    intent = make_intent(mnd)
    d, o = allow(intent)
    log.append(intent, d, o)
    cp = log.checkpoint()
    cp.sig = "00" * 64  # garbage signature, right length
    ok, errors = Verifier().verify(log)
    assert not ok
    assert any("bad Ed25519 signature" in e for e in errors)


# --- scope consistency -----------------------------------------------------


def test_allow_over_per_tx_max_flagged(tmp_path):
    mnd = make_mandate()  # per_tx_max = 5 USDC
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    intent = make_intent(mnd, amount=Money(currency="USDC", minor=9_000_000))  # 9 > 5
    # Record an ALLOW that should never have happened.
    d = Decision(intent_id=intent.intent_id, verdict=Verdict.ALLOW, reason="forged")
    o = Outcome(state="settled", settlement_ref="x")
    log.append(intent, d, o)
    ok, errors = Verifier().verify(log, DictMandates(mnd))
    assert not ok
    assert any("per_tx_max" in e for e in errors)


def test_allow_to_disallowed_counterparty_flagged(tmp_path):
    mnd = make_mandate()  # allow-list: cp_api + svc_*
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    intent = make_intent(mnd, counterparty_id="cp_evil")
    d = Decision(intent_id=intent.intent_id, verdict=Verdict.ALLOW, reason="forged")
    o = Outcome(state="settled", settlement_ref="x")
    log.append(intent, d, o)
    ok, errors = Verifier().verify(log, DictMandates(mnd))
    assert not ok
    assert any("counterparty" in e for e in errors)


def test_pattern_counterparty_allowed(tmp_path):
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    intent = make_intent(mnd, counterparty_id="svc_payments")  # matches svc_*
    d, o = allow(intent)
    log.append(intent, d, o)
    ok, errors = Verifier().verify(log, DictMandates(mnd))
    assert ok, errors


def test_deny_not_scope_checked(tmp_path):
    # A DENY for an over-budget intent is correct and must NOT be flagged.
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    intent = make_intent(mnd, amount=Money(currency="USDC", minor=9_000_000))
    d, o = deny(intent)
    log.append(intent, d, o)
    ok, errors = Verifier().verify(log, DictMandates(mnd))
    assert ok, errors


def test_allow_citing_missing_mandate_flagged(tmp_path):
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    intent = make_intent(mnd)
    d, o = allow(intent)
    log.append(intent, d, o)
    # Verify with an empty mandate source — ALLOW can't be justified.
    ok, errors = Verifier().verify(log, DictMandates())
    assert not ok
    assert any("cannot produce" in e for e in errors)


def test_expired_mandate_allow_flagged(tmp_path):
    mnd = make_mandate(expires_at=utcnow() - timedelta(seconds=1))
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    intent = make_intent(mnd)
    d, o = allow(intent)
    log.append(intent, d, o)
    ok, errors = Verifier().verify(log, DictMandates(mnd))
    assert not ok
    assert any("expiry" in e for e in errors)


# --- dispute export --------------------------------------------------------


def test_dispute_export_bundle(tmp_path):
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    target = make_intent(mnd)
    d, o = allow(target, ref="rail_tx_999")
    log.append(target, d, o)
    # a couple of later entries so the inclusion proof has a forward run
    for i in range(2):
        nxt = make_intent(mnd)
        d2, o2 = allow(nxt, ref=f"later_{i}")
        log.append(nxt, d2, o2)
    log.checkpoint()

    bundle = export(target.intent_id, log, DictMandates(mnd))
    body = bundle["body"]
    assert body["kind"] == "curb.dispute_bundle.v1"
    assert body["settlement_ref"] == "rail_tx_999"
    assert body["mandate"]["mandate_id"] == mnd.mandate_id
    assert body["inclusion_proof"]["entry"]["seq"] == 0
    assert len(body["inclusion_proof"]["chain_after"]) == 2
    assert body["inclusion_proof"]["checkpoint"] is not None

    # Bundle signature must verify against the bundle's pubkey.
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(bundle["pubkey"]))
    pub.verify(bytes.fromhex(bundle["sig"]), canonical_json(body).encode("utf-8"))


def test_dispute_unknown_intent_raises(tmp_path):
    mnd = make_mandate()
    log = AuditLog(str(tmp_path / "audit.jsonl"))
    intent = make_intent(mnd)
    d, o = allow(intent)
    log.append(intent, d, o)
    with pytest.raises(DisputeError):
        export("int_does_not_exist", log, DictMandates(mnd))


# --- CLI -------------------------------------------------------------------


def _seed_log(path: str) -> str:
    mnd = make_mandate()
    log = AuditLog(path)
    intent = make_intent(mnd)
    d, o = allow(intent, ref="cli_ref")
    log.append(intent, d, o)
    log.checkpoint()
    return intent.intent_id


def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
    """Invoke the CLI in a subprocess.

    Bootstraps the repo root onto sys.path before running ``curb.cli`` so the
    test works under an embeddable Python distribution too (which ignores cwd
    and PYTHONPATH). This exercises the exact cli.main() entrypoint that
    ``python -m curb.cli`` runs.
    """
    root = str(_repo_root())
    code = (
        "import sys, runpy;"
        f"sys.path.insert(0, {root!r});"
        "runpy.run_module('curb.cli', run_name='__main__')"
    )
    return subprocess.run(
        [sys.executable, "-c", code, *cli_args],
        capture_output=True, text=True, cwd=root,
    )


def test_cli_verify_ok(tmp_path):
    p = str(tmp_path / "audit.jsonl")
    _seed_log(p)
    r = _run_cli("verify", p)
    assert r.returncode == 0, r.stderr
    assert "OK" in r.stdout


def test_cli_dispute_outputs_bundle(tmp_path):
    p = str(tmp_path / "audit.jsonl")
    intent_id = _seed_log(p)
    r = _run_cli("dispute", intent_id, p)
    assert r.returncode == 0, r.stderr
    bundle = json.loads(r.stdout)
    assert bundle["body"]["intent_id"] == intent_id


def _repo_root():
    import pathlib
    return pathlib.Path(__file__).resolve().parent.parent
