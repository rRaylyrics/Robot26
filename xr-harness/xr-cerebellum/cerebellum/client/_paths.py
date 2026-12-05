"""Resolve the existing runtime modules in a checkout or installed image."""
import os
import sys
from pathlib import Path


def configure_imports():
    root = Path(__file__).resolve().parent.parent
    platform = root / 'platform'
    for path in (root / 'robot' / 'src', platform):
        if str(path) not in sys.path:
            sys.path.append(str(path))
    os.environ.setdefault('CEREBELLUM_PLATFORM_DIR', str(platform))
    os.environ.setdefault('CEREBELLUM_PLATFORM_PYTHON', sys.executable)
