"""Curb command-line tools.

OWNER: backend-audit.

    python -m curb.cli verify <logfile>
    python -m curb.cli dispute <intent_id> <logfile>

`verify` re-derives the hash chain and checks checkpoint signatures; with no
mandate source available on disk it reports chain integrity only (the in-process
demo wires a live MandateStore for the full scope check). `dispute` prints the
signed evidence bundle as JSON.
"""
from __future__ import annotations

import argparse
import json
import sys

from curb.audit import AuditLog
from curb.dispute import DisputeError, export
from curb.verifier import Verifier


def _load_log(logfile: str) -> AuditLog:
    # Construct read-only-ish (don't sign just by loading).
    return AuditLog(logfile, sign=False)


def cmd_verify(args: argparse.Namespace) -> int:
    log = _load_log(args.logfile)
    ok, errors = Verifier().verify(log, mandates=None)
    n = len(log.entries)
    ncp = len(log.checkpoints)
    if ok:
        print(f"OK  chain valid: {n} entr{'y' if n == 1 else 'ies'}, "
              f"{ncp} checkpoint{'' if ncp == 1 else 's'} verified.")
        return 0
    print(f"FAIL  chain INVALID: {n} entries, {len(errors)} problem(s):", file=sys.stderr)
    for e in errors:
        print(f"  - {e}", file=sys.stderr)
    return 1


def cmd_dispute(args: argparse.Namespace) -> int:
    log = _load_log(args.logfile)
    try:
        bundle = export(args.intent_id, log, mandates=None)
    except DisputeError as exc:
        print(f"FAIL  {exc}", file=sys.stderr)
        return 1
    print(json.dumps(bundle, indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="curb.cli", description="Curb audit tools")
    sub = p.add_subparsers(dest="command", required=True)

    pv = sub.add_parser("verify", help="re-derive and verify an audit log")
    pv.add_argument("logfile")
    pv.set_defaults(func=cmd_verify)

    pd = sub.add_parser("dispute", help="export a signed dispute bundle for an intent")
    pd.add_argument("intent_id")
    pd.add_argument("logfile")
    pd.set_defaults(func=cmd_dispute)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
