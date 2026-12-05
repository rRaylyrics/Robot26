"""Declarative watcher/monitor provider packages (no code execution).

See :mod:`plugins.launch_providers.catalog` for the closed manifest schema and
the security boundary.  The host consumes the candidates through
``plugins.extensions`` and still renders argv through the shipped
``launch.providers`` catalog.
"""
from .catalog import (
    LAUNCH_PROVIDER_PACKAGE_KIND,
    LAUNCH_PROVIDER_PROTOCOL,
    LAUNCH_PROVIDER_VERSION,
    MANIFEST_ROOT,
    MAX_MANIFESTS,
    MAX_MANIFEST_BYTES,
    PROFILE_EXAMPLE,
    LaunchProviderPackage,
    LaunchProviderPackageError,
    candidates,
    discover,
    parse_manifest,
)

__all__ = [
    "LAUNCH_PROVIDER_PACKAGE_KIND",
    "LAUNCH_PROVIDER_PROTOCOL",
    "LAUNCH_PROVIDER_VERSION",
    "MANIFEST_ROOT",
    "MAX_MANIFESTS",
    "MAX_MANIFEST_BYTES",
    "PROFILE_EXAMPLE",
    "LaunchProviderPackage",
    "LaunchProviderPackageError",
    "candidates",
    "discover",
    "parse_manifest",
]
