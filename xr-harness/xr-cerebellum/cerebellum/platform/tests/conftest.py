"""Platform test bootstrap: isolate developer state and fix module import paths.

Two problems this module solves *before any test module is imported*:

1. **Developer state leaks into the build.** :mod:`data_root` resolves
   `/data/cerebellum` → repository `var/` on a bare-metal checkout.  A
   developer machine therefore has a real
   `var/system0-connections.json` (e.g. pointing at `192.0.2.133:50055`);
   that file makes `SYSTEM0_REGISTRY` look explicitly configured, so
   `client.runtime` clears `SYSTEM0_BY_ID` and re-discovers from the adapter.
   The legacy catalog profiles then lose their `checks` and their
   `action_chunk_alignment`/`max_action_interpolation` values, and dozens of
   catalog tests fail for a reason that has nothing to do with the code under
   test.  Pointing `CEREBELLUM_DATA_ROOT` at a throw-away directory for the
   whole session makes the suite depend only on the source tree.

2. **Import roots differ between the checkout and the deployed image.** Tests
   import both bare platform modules (`import system0_inputs`) and the
   repository package form (`from cerebellum.platform.tests...`).  In the
   image everything is installed; in a checkout both roots must be on
   `sys.path`.  Adding them here keeps every test file free of path hacks.

The bootstrap is deliberately idempotent and never overrides an operator's
explicit `CEREBELLUM_DATA_ROOT` (so `CEREBELLUM_DATA_ROOT=/tmp/x pytest ...`
still works, and a deployment can point tests at a prepared fixture root).
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent      # cerebellum/platform/tests
PLATFORM_DIR = TESTS_DIR.parent                   # cerebellum/platform
CEREBELLUM_DIR = PLATFORM_DIR.parent              # cerebellum
REPO_ROOT = CEREBELLUM_DIR.parent                 # checkout root


def _isolate_data_root() -> None:
    """Give the session a private data root so `var/` can never leak in."""
    existing = os.environ.get("CEREBELLUM_DATA_ROOT", "").strip()
    if existing:
        return
    root = Path(tempfile.mkdtemp(prefix="cerebellum-test-data-"))
    os.environ["CEREBELLUM_DATA_ROOT"] = str(root)
    # Anything that already resolved a path at import time is not affected (the
    # bootstrap runs before test modules import), but keeping a handle lets an
    # operator inspect leftovers when a test writes unexpectedly.
    os.environ.setdefault("CEREBELLUM_TEST_DATA_ROOT", str(root))


def _bootstrap_sys_path() -> None:
    """Put the checkout-style import roots on sys.path (idempotent)."""
    candidates = [
        CEREBELLUM_DIR,                  # `from cerebellum.platform...`
        PLATFORM_DIR,                    # `import system0_inputs`
        REPO_ROOT,                       # `cerebellum` as a namespace package
        CEREBELLUM_DIR / "robot" / "src",  # cerebellum_robot when not installed
        CEREBELLUM_DIR / "motion",       # motion helpers used by some modules
    ]
    # Keep the platform server ahead of the historical motion/server.py.
    candidates.remove(PLATFORM_DIR)
    candidates.insert(0, PLATFORM_DIR)
    for candidate in reversed(candidates):
        text = str(candidate)
        if candidate.is_dir():
            # The current working directory may already be present near the
            # end of sys.path. Move it rather than skipping it; otherwise a
            # newly inserted motion/ root wins over platform/server.py.
            while text in sys.path:
                sys.path.remove(text)
            sys.path.insert(0, text)


_isolate_data_root()
_bootstrap_sys_path()

# Legacy catalog is the deterministic starting point for unit tests; RAP
# discovery is exercised with explicit stubs (see test_rap_discovery).
os.environ.setdefault("CEREBELLUM_SYSTEM0_LEGACY", "1")


@pytest.fixture(scope="session", autouse=True)
def isolate_legacy_task_logs(tmp_path_factory):
    from data_sources import data_root

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(data_root, "LEGACY_TASK_LOG_ROOT",
                      str(tmp_path_factory.mktemp("legacy-task-logs")))
        yield


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001 - pytest hook
    """Drop the throw-away data root (best effort; never fails the run)."""
    if os.environ.get("CEREBELLUM_TEST_DATA_ROOT"):
        shutil.rmtree(os.environ["CEREBELLUM_TEST_DATA_ROOT"], ignore_errors=True)
