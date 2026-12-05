"""Explicit, build-time allowlist of trusted toolset modules.

The allowlist is a tuple of tiny loader functions, not imported modules.  Each
loader performs one fixed relative import *inside the function* and returns the
contribution's ``descriptors`` factory.  A module that fails to import is
therefore isolated to that one entry: the remaining entries still load, and the
host still owns registration.  A manifest is intentionally not an input here:
it cannot name a module, path, entry point or URL, and this package never calls
``importlib`` with a manifest/profile value.

Diagnostics contain only a fixed category and the exception class name.  They
never include the module path or the original exception text.
"""
from __future__ import annotations


def _load_demo_readonly():
    """Fixed source-allowlist entry for the bundled read-only contribution."""
    from . import demo_readonly

    return demo_readonly.descriptors


#: Static allowlist.  Adding a trusted toolset = add its module + manifest and
#: append one explicit loader function here.  Nothing in the profile/manifest
#: can extend this tuple.
LOADERS = (_load_demo_readonly,)


def _category(exc: BaseException) -> str:
    """Return a path-free diagnostic category for one isolated failure."""
    name = type(exc).__name__
    if not name.isidentifier() or len(name) > 64:
        return "Exception"
    return name


def load_descriptors(mcp_toolsets):
    """Build all allowlisted descriptors with the host's trusted types.

    Import and factory are isolated separately so one contribution cannot
    abort its siblings, and a failure never carries path or exception text into
    the host catalog.
    """
    descriptors = []
    diagnostics = []
    for load in LOADERS:
        try:
            factory = load()
        except Exception as exc:  # noqa: BLE001 - one contribution stays isolated
            diagnostics.append(
                f"contribution import failed ({_category(exc)})")
            continue
        try:
            items = factory(mcp_toolsets)
            descriptors.extend(items or ())
        except Exception as exc:  # noqa: BLE001 - one contribution stays isolated
            diagnostics.append(
                f"contribution factory failed ({_category(exc)})")
    return tuple(descriptors), tuple(diagnostics)
