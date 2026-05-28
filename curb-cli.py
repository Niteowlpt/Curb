#!/usr/bin/env python3
"""Repo-root launcher for the Curb CLI.

Why this exists: the only Python interpreters on the demo machine are EMBEDDABLE
distributions whose `python3NN._pth` disables cwd/PYTHONPATH on sys.path, so the
documented `python -m curb.cli ...` cannot import the `curb` package. This shim
puts the repo root on sys.path first, then hands off to the real CLI. On a normal
(non-embeddable) Python, `python -m curb.cli ...` works directly and this shim is
just a convenience.

Usage (identical subcommands to `python -m curb.cli`):
    python curb-cli.py verify <logfile>
    python curb-cli.py dispute <intent_id> <logfile>
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from curb.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
