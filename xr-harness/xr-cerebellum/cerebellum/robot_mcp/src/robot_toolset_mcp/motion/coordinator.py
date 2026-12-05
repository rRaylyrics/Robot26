"""Mutual exclusion for robot motion initiated by the MCP process."""

from __future__ import annotations

import threading
from contextvars import ContextVar
from contextlib import contextmanager


class MotionCoordinator:
    """One process-local owner for all robot motion except SafeStop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: str | None = None
        self._session = ContextVar("motion_session", default=None)

    @property
    def owner(self) -> str | None:
        with self._lock:
            return self._owner

    def claim(self, owner: str) -> None:
        with self._lock:
            if self._owner is not None:
                raise RuntimeError(f"robot motion is already owned by {self._owner}")
            self._owner = owner

    def release(self, owner: str) -> None:
        with self._lock:
            if self._owner == owner:
                self._owner = None

    @contextmanager
    def session(self, owner):
        """Reserve motion across a policy; its child handlers retain normal validation."""
        self.claim(owner)
        token = self._session.set(owner)
        try:
            yield
        finally:
            self._session.reset(token)
            self.release(owner)

    @contextmanager
    def external_motion(self, owner: str):
        if self._session.get() is not None and self._session.get() == self.owner:
            yield
            return
        self.claim(owner)
        try:
            yield
        finally:
            self.release(owner)


__all__ = ["MotionCoordinator"]
