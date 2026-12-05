"""CPU accounting for platform-owned WebRTC loops and relay encode jobs."""

from concurrent.futures import ThreadPoolExecutor

from aiortc.codecs.base import Encoder

from cpu_accounting import checkpoint_cpu, cpu_scope


def start_loop_accounting(loop):
    # Both media loops run on dedicated threads. A checkpoint publishes their
    # CPU time while the loop is alive, even when no frames arrive.
    def checkpoint():
        checkpoint_cpu()
        loop.call_later(1, checkpoint)

    loop.call_later(1, checkpoint)


class RelayExecutor(ThreadPoolExecutor):
    """Measure aiortc's synchronous encoder call on the executor thread."""

    def submit(self, fn, /, *args, **kwargs):
        if isinstance(getattr(fn, "__self__", None), Encoder) and fn.__name__ == "encode":
            fn = cpu_scope("preview_encode")(fn)
        return super().submit(fn, *args, **kwargs)
