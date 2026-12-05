"""Opt-in shadow-watcher namespace.

Separate from the telemetry plugin loader: no ``plugin.yaml`` at this level, no
directory scanning, and an explicit deployment profile selects trusted
evaluator packages by id.  An unset profile means the family is fully off.
"""
from .profile import PROFILE_ENV, load_profile
from .service import ShadowWatcherService

__all__ = ["PROFILE_ENV", "load_profile", "ShadowWatcherService"]
