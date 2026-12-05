#!/usr/bin/env python3
"""Compatibility entrypoint for `python3 cerebellum/xrctl.py`.

The implementation lives in cerebellum/scripts/xrctl.py.  Keep this shim so
existing client/operator invocations and docs that point at the old path keep
working; new code should call the scripts/ copy directly.
"""
from pathlib import Path
import runpy


if __name__ == "__main__":
    runpy.run_path(
        str(Path(__file__).resolve().parent / "scripts" / "xrctl.py"),
        run_name="__main__",
    )
