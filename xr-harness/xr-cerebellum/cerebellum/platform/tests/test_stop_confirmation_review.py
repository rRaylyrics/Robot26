"""Independent review: an early idle result cannot replace terminal proof."""
import threading
import pytest

from execution.gateway import ControlError
from test_command_gateway import gated_system, action, _consume, _run_stop


@pytest.mark.parametrize("local_cancel", [False, True])
def test_stream_loss_after_early_idle_keeps_stop_unconfirmed(gated_system, local_cancel):
    gateway, connection = gated_system
    events, stream_errors, result, errors = [], [], {}, []
    callbacks = []
    consumer = threading.Thread(target=_consume, args=(gateway.execute('robot', 'vla', action(), register_cancel=lambda callback: callbacks.append(callback)), events, stream_errors))
    consumer.start()
    assert connection.terminal_waiting.wait(1)
    worker = threading.Thread(target=_run_stop, args=(gateway.prepare_stop("robot", "review stop"), result, errors))
    worker.start()
    assert connection.early_idle_done.wait(1)
    # Lose the feedback stream after idle succeeded. Cleanup cancel only
    # returns running, so neither feedback nor cleanup confirms termination.
    (callbacks[0] if local_cancel else connection.calls[0].cancel)()
    consumer.join(2)
    worker.join(2)
    assert not consumer.is_alive() and not worker.is_alive()
    assert stream_errors
    assert not result
    assert len(errors) == 1 and isinstance(errors[0], ControlError)
    assert gateway.snapshot('robot')['blocked']

    # A subsequent explicit stop can recover after the failed stream exits.
    assert gateway.prepare_stop("robot", "explicit retry")()["ok"]
    assert not gateway.snapshot("robot")["blocked"]
