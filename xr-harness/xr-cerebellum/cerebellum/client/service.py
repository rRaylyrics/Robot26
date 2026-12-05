"""Python entry point to the same runtime used by the WebUI HTTP API."""
from . import runtime


class ClientRuntime:
    """A handle to the process-owned runtime, not a second state machine.

    Keep the calling process alive while a submitted task is running. Creating
    a handle does not start an HTTP listener, task, or background device reader.
    Return values and control-plane exceptions match the HTTP transport.
    """

    def status(self):
        return runtime._snapshot()

    def describe(self, domains=None, *, include_robot=False):
        return runtime._control_plane_snapshot(domains, include_robot=include_robot)

    def run(self, request, *, headers=None):
        return runtime.submit_run(request, headers=headers)

    def control(self, request, *, headers=None):
        return runtime._control_plane_operation(request, headers)
