"""Resident robot client, independent of the WebUI and HTTP transport.

The first split retains one runtime per process. Multiple ClientRuntime handles
share that runtime; independent robots use separate client processes.
"""


def __getattr__(name):
    if name == 'ClientRuntime':
        from .service import ClientRuntime
        return ClientRuntime
    raise AttributeError(name)
