"""Developer-only dispatch regression for server.serve; no device backend is touched."""

import asyncio
from types import SimpleNamespace

import pytest

from rap import server
from rap.adapters.robodojo.adapter import RoboDojoAdapter



class FakeAdapter:
    def __init__(self, label):
        self.label = label
        self.capabilities = {}
        self.devices = [SimpleNamespace(instance_id='device', parent_id='')]
        self.env = None
        self.worker = SimpleNamespace(info={})
        self.closed = False

    def close(self):
        self.closed = True


class FakeRuntime:
    def __init__(self, *args, **kwargs):
        self.args, self.kwargs = args, kwargs
        self.closed = False

    async def close(self):
        self.closed = True


class FakeServer:
    async def stop(self, timeout):
        pass


class ImmediateEvent:
    def set(self):
        pass

    async def wait(self):
        return True


@pytest.fixture
def dispatched(monkeypatch):
    made, wrapped, calls, runtimes = [], [], [], []

    def factory(label):
        def make(*args, **kwargs):
            made.append(label)
            calls.append((label, kwargs))
            return FakeAdapter(label)
        return make

    class RecordingRuntime(FakeRuntime):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            runtimes.append(self)

    monkeypatch.setattr(RoboDojoAdapter, 'launch', factory('robodojo'))
    monkeypatch.setattr(server, 'Runtime', RecordingRuntime)

    async def start(runtime, bind):
        return FakeServer(), 12345
    monkeypatch.setattr(server, 'start_server', start)
    monkeypatch.setattr(server, 'asyncio', SimpleNamespace(
        to_thread=asyncio.to_thread, Event=ImmediateEvent,
        get_running_loop=asyncio.get_running_loop))
    from rap.adapters.common import arm_group as arm_group_module

    def fake_arm_group(adapter, name, config):
        wrapped.append(name)
        return adapter
    monkeypatch.setattr(arm_group_module, 'ArmGroup', fake_arm_group)
    return made, wrapped, calls, runtimes


def args_for(*extra):
    return server.build_parser().parse_args(['--bind', '127.0.0.1:0', *extra])


@pytest.mark.parametrize('choice', [(), ('--adapter', 'robodojo')])
def test_server_dispatches_robodojo_once(dispatched, choice):
    made, wrapped, _, _ = dispatched
    asyncio.run(server.serve(args_for(*choice)))
    assert made == wrapped == ['robodojo']


def test_server_rejects_unknown_adapter():
    with pytest.raises(SystemExit) as exc:
        args_for('--adapter', 'unsupported')
    assert exc.value.code == 2


@pytest.mark.parametrize('calibrated_arms,flags,enabled', [
    (('arm1', 'arm2'), (), True), ((), (), False), (('arm1',), (), False),
    (('arm1', 'arm2'), ('--no-normalized-gripper',), False),
    (('arm1', 'arm2'), ('--normalized-gripper',), True),
])
def test_robodojo_uses_loaded_opening_calibration_by_default(
        dispatched, monkeypatch, calibrated_arms, flags, enabled):
    from rap.adapters.robodojo import policy

    native = FakeAdapter('robodojo')
    native.worker.info['gripper_opening_maps'] = {arm: {} for arm in calibrated_arms}
    monkeypatch.setattr(RoboDojoAdapter, 'launch', lambda **kwargs: native)
    normalized = FakeAdapter('robodojo-opening')
    monkeypatch.setattr(policy, 'opening_interface', lambda adapter: normalized)
    _, _, _, runtimes = dispatched
    asyncio.run(server.serve(args_for('--adapter', 'robodojo', *flags)))
    assert runtimes[-1].args[1] is (normalized if enabled else native)
