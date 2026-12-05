"""Request-scoped permissions for tools nested inside a code policy."""
from contextlib import contextmanager
from contextvars import ContextVar

_allowed = ContextVar('robot_mcp_allowed_tools', default=None)


def allowed_tools():
    return _allowed.get()


@contextmanager
def tool_scope(names):
    parent = _allowed.get()
    selected = None if names is None else frozenset(names)
    if parent is not None:
        selected = parent if selected is None else parent & selected
    token = _allowed.set(selected)
    try:
        yield
    finally:
        _allowed.reset(token)
