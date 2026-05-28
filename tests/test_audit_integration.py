"""Audit + verifier + dispute integration through the FULL stack.

Unlike test_audit.py (backend-audit's unit tests), these drive the real
EnforcementPoint -> PDP -> Ledger -> AuditLog end to end, then:
  * verify the persisted chain (integrity + checkpoint signature + scope
    consistency against the live MandateStore) reports VALID;
  * prove tamper-evidence: editing a persisted entry makes verify FAIL;
  * prove the scope-consistency check catches an ALLOW that the cited mandate
    would not justify (a forged approval);
  * export a dispute bundle for a real intent and check its shape + signature;
  * run the CLI `verify` entrypoint on a real on-disk log.
"""
from __future__ import annotations

import json
import runpy
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

from curb.audit import AuditLog, canonical_json
from curb.dispute import DisputeError, export
from curb.enforcement import EnforcementPoint
from curb.ledger import Ledger
from curb.models import Verdict
from curb.pdp import PolicyDecisionPoint
from curb.rails import MockFacilitator
from curb.store import MandateStore
from curb.verifier import Verifier

from conftest import eur, make_intent, make_mandate, make_scope

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _full_stack(log_path: Path, facilitator=None):
    led = Ledger()
    store = MandateStore()
    log = AuditLog(str(log_path), sign=True)
    pdp = PolicyDecisionPoint(led, store, log)
    ep = EnforcementPoint(pdp, facilitator or MockFacilitator(), log)
    return ep, pdp, led, store, log


def _seed_mandate(store, *, cp_ids=("merchant_api",)):
    m = make_mandate(
        scope=make_scope(
            per_tx_max=eur("50.00"),
            total_cap=eur("1000.00"),
            cp_mode="allow",
            cp_ids=list(cp_ids),
        )
    )
    store.put(m)
    return m


# --- happy path: real log verifies valid ------------------------------------

def test_full_stack_log_verifies_valid(tmp_log):
    ep, pdp, led, store, log = _full_stack(tmp_log)
    m = _seed_mandate(store)

    r1 = ep.pay(make_intent(m, amount=eur("5.00"), counterparty_id="merchant_api"))
    r2 = ep.pay(make_intent(m, amount=eur("9.00"), counterparty_id="merchant_api"))
    log.checkpoint()

    assert r1["verdict"] == "ALLOW" and r2["verdict"] == "ALLOW"
    assert len(log.entries) == 2

    # reload from disk to prove persistence, then verify with the live mandates
    reloaded = AuditLog(str(tmp_log), sign=False)
    ok, errors = Verifier().verify(reloaded, mandates=store)
    assert ok, errors
    assert len(reloaded.entries) == 2
    assert len(reloaded.checkpoints) == 1


def test_chain_links_seq_and_prev_hash(tmp_log):
    ep, pdp, led, store, log = _full_stack(tmp_log)
    m = _seed_mandate(store)
    for _ in range(3):
        ep.pay(make_intent(m, amount=eur("1.00"), counterparty_id="merchant_api"))

    entries = log.entries
    assert [e.seq for e in entries] == [0, 1, 2]
    assert entries[0].prev_hash == ""  # genesis
    assert entries[1].prev_hash == entries[0].entry_hash
    assert entries[2].prev_hash == entries[1].entry_hash


# --- tamper evidence --------------------------------------------------------

def test_tampered_entry_fails_verification(tmp_log):
    ep, pdp, led, store, log = _full_stack(tmp_log)
    m = _seed_mandate(store)
    ep.pay(make_intent(m, amount=eur("5.00"), counterparty_id="merchant_api"))
    ep.pay(make_intent(m, amount=eur("6.00"), counterparty_id="merchant_api"))
    log.checkpoint()

    # Tamper the first persisted entry: bump the amount in the JSONL on disk.
    lines = tmp_log.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0])
    assert rec.get("kind") in (None, "entry")
    rec["intent"]["amount"]["minor"] = 500_000_00  # inflate the paid amount
    lines[0] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    tmp_log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    reloaded = AuditLog(str(tmp_log), sign=False)
    ok, errors = Verifier().verify(reloaded, mandates=store)
    assert not ok
    # the tampered entry's hash no longer matches, breaking it + the chain after
    assert any("entry_hash tampered" in e or "prev_hash broken" in e for e in errors), errors


def test_checkpoint_detects_post_signing_rewrite(tmp_log):
    """Sign a checkpoint, then rewrite an entry's hash. The signature is still
    valid but commits to a head the rewritten chain no longer produces."""
    ep, pdp, led, store, log = _full_stack(tmp_log)
    m = _seed_mandate(store)
    ep.pay(make_intent(m, amount=eur("5.00"), counterparty_id="merchant_api"))
    log.checkpoint()  # signs head at seq 0

    lines = tmp_log.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0])
    rec["entry_hash"] = "deadbeef" * 8  # forge the stored hash
    lines[0] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    tmp_log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    reloaded = AuditLog(str(tmp_log), sign=False)
    ok, errors = Verifier().verify(reloaded)
    assert not ok
    assert errors


# --- scope-consistency: catching a forged ALLOW ----------------------------

def test_verifier_flags_allow_inconsistent_with_mandate(tmp_log):
    """Forge an ALLOW that the cited mandate would forbid (amount over per_tx_max)
    and re-seal the chain so integrity passes. The scope-consistency check must
    still catch it when given the mandate source."""
    ep, pdp, led, store, log = _full_stack(tmp_log)
    m = _seed_mandate(store)  # per_tx_max 50.00
    ep.pay(make_intent(m, amount=eur("5.00"), counterparty_id="merchant_api"))

    # Forge: rewrite the entry's amount to 500.00 (>50 cap) AND recompute the
    # hash so chain integrity passes — only the mandate cross-check can catch it.
    from curb.audit import compute_entry_hash

    entry = log.entries[0]
    entry.intent.amount = eur("500.00")
    entry.entry_hash = compute_entry_hash(entry.prev_hash, entry)

    ok_integrity, errs_integrity = Verifier().verify(log, mandates=None)
    assert ok_integrity, f"integrity should pass after re-sealing: {errs_integrity}"

    ok_scope, errs_scope = Verifier().verify(log, mandates=store)
    assert not ok_scope
    assert any("per_tx_max" in e for e in errs_scope), errs_scope


def test_verifier_does_not_flag_deny(tmp_log):
    """A DENY needs no scope justification; the verifier must not flag it."""
    ep, pdp, led, store, log = _full_stack(tmp_log)
    m = _seed_mandate(store)
    # over per_tx -> DENY, still audited
    ep.pay(make_intent(m, amount=eur("9999.00"), counterparty_id="merchant_api"))
    assert log.entries[0].decision.verdict is Verdict.DENY
    ok, errors = Verifier().verify(log, mandates=store)
    assert ok, errors


# --- dispute export ---------------------------------------------------------

def test_dispute_export_bundle_shape_and_signature(tmp_log):
    ep, pdp, led, store, log = _full_stack(tmp_log)
    m = _seed_mandate(store)
    intent = make_intent(m, amount=eur("5.00"), counterparty_id="merchant_api")
    res = ep.pay(intent)
    log.checkpoint()
    assert res["verdict"] == "ALLOW"

    bundle = export(intent.intent_id, log, mandates=store)
    body = bundle["body"]
    assert body["kind"] == "curb.dispute_bundle.v1"
    assert body["intent_id"] == intent.intent_id
    assert body["settlement_ref"] == res["settlement_ref"]
    assert body["mandate"]["mandate_id"] == m.mandate_id
    assert body["decision"]["verdict"] == "ALLOW"
    assert body["inclusion_proof"]["entry"]["seq"] == 0
    assert body["inclusion_proof"]["checkpoint"] is not None

    # The bundle signature is over the canonical body and checks out.
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(bundle["pubkey"]))
    pub.verify(bytes.fromhex(bundle["sig"]), canonical_json(body).encode("utf-8"))  # raises on mismatch


def test_dispute_export_unknown_intent_raises(tmp_log):
    ep, pdp, led, store, log = _full_stack(tmp_log)
    _seed_mandate(store)
    try:
        export("int_nonexistent", log, mandates=store)
        assert False, "expected DisputeError"
    except DisputeError:
        pass


# --- CLI verify on a real on-disk log --------------------------------------

def _run_cli(*cli_args: str) -> subprocess.CompletedProcess:
    """Invoke the CLI like `python -m curb.cli ...`, bootstrapping sys.path so it
    works under the embeddable Python here too (ignores cwd/PYTHONPATH)."""
    code = (
        "import sys, runpy;"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r});"
        "runpy.run_module('curb.cli', run_name='__main__')"
    )
    return subprocess.run(
        [sys.executable, "-c", code, *cli_args],
        capture_output=True, text=True, cwd=str(_REPO_ROOT),
    )


def test_cli_verify_reports_ok_on_valid_log(tmp_log):
    ep, pdp, led, store, log = _full_stack(tmp_log)
    m = _seed_mandate(store)
    ep.pay(make_intent(m, amount=eur("5.00"), counterparty_id="merchant_api"))
    log.checkpoint()

    r = _run_cli("verify", str(tmp_log))
    assert r.returncode == 0, r.stderr
    assert "OK" in r.stdout
    assert "chain valid" in r.stdout


def test_cli_verify_reports_fail_on_tampered_log(tmp_log):
    ep, pdp, led, store, log = _full_stack(tmp_log)
    m = _seed_mandate(store)
    ep.pay(make_intent(m, amount=eur("5.00"), counterparty_id="merchant_api"))

    # tamper
    lines = tmp_log.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0])
    rec["intent"]["amount"]["minor"] = 999_999_99
    lines[0] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    tmp_log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    r = _run_cli("verify", str(tmp_log))
    assert r.returncode == 1
    assert "INVALID" in r.stderr or "FAIL" in r.stderr
