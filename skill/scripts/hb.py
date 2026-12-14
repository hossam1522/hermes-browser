#!/usr/bin/env python3
"""Thin CLI shim for the hb package."""
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from hb import *  # noqa: F401,F403,E402
from hb.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
