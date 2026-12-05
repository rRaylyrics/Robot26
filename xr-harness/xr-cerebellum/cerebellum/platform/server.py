#!/usr/bin/env python3
"""Compatibility entry point for the shared resident client runtime."""
from pathlib import Path
import sys

_root = str(Path(__file__).resolve().parent.parent)
if _root not in sys.path:
    sys.path.insert(0, _root)
from client import runtime as _runtime

if __name__ == '__main__':
    from client.http_api import main
    main()
else:
    # Existing domain modules, patches and SDK handles see the same state.
    sys.modules[__name__] = _runtime
