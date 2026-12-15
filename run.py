#!/usr/bin/env python3
"""SYNHELM launcher.

    python run.py            -> open the browser UI
    python run.py --help     -> CLI

Only the standard library is needed to get this far; requirements are installed
on first run by synhelm.bootstrap.
"""
import sys

if sys.version_info < (3, 9):
    sys.exit("SYNHELM needs Python 3.9 or newer (found %s)." % sys.version.split()[0])

import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from synhelm.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
