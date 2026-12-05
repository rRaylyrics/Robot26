"""Bounded WHEP startup ownership: survive one retry, then fall back cleanly."""
import threading
import time
import pytest
import grpc
from types import SimpleNamespace

from google.protobuf.struct_pb2 import Struct
from cerebellum_robot.rap_protocol import rap_pb2 as pb
import observations.service as service_module
from observations.service import Service
from observations.whep import _WhepStreams


class _Clock:
    """Virtual monotonic clock; Service sees it, the test uses real time."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return 1_700_000_000.0 + self.now

    def time_ns(self):
        return int(self.time() * 1_000_000_000)

    def advance(self, seconds):
        self.now += max(0.0, float(seconds))


def _description(*instances):
    return pb.Description(protocol_version='2', capabilities=[
        pb.CapabilityInstance(instance_id=name, capability='rgb',
                              definition=pb.CapabilityDefinition(kind='observation'))
        for name in instances])


def _device(*instances, state=None):
    state = state or SimpleNamespace(reads=0)
    return SimpleNamespace(describe=lambda timeout: _description(*instances),
                           state=state,
                           channel=SimpleNamespace(close=lambda: None))


def _payload(timestamp_ms):
    # The store only needs plane sizes here; no decoder is involved.
    frame = SimpleNamespace(planes=[SimpleNamespace(buffer_size=3)])
    return {'frame': frame, 'timestamp_unix_ms': timestamp_ms,
            'clock_id': 'platform.receipt', 'timestamp_source': 'receive_wallclock',
            'stream_epoch': 'epoch-1'}


@pytest.mark.parametrize('blocked', [False, True])
def test_fallback_retries_video_after_releasing_rap_even_when_read_stalls(blocked):
    media, calls = [], []
    active_reads = 0

    class Deadline(grpc.RpcError):
        def code(self): return grpc.StatusCode.DEADLINE_EXCEEDED

    class Call:
        def __init__(self, request, timeout):
            nonlocal active_reads
            assert timeout is not None and timeout > 0
            self.target, self.deadline = request.targets[0], time.monotonic()+timeout
            self.cancelled = False
            active_reads += 1
            calls.append(self)

        def __iter__(self): return self

        def __next__(self):
            if self.cancelled: raise StopIteration
            time.sleep(max(0, self.deadline-time.monotonic()) if blocked else .005)
            if time.monotonic() >= self.deadline: raise Deadline()
            return pb.DataFrame(samples=[pb.Sample(target=self.target,
                timestamp_unix_ns=time.time_ns(), clock_id='fixture')])

        def cancel(self):
            nonlocal active_reads
            if not self.cancelled:
                active_reads -= 1
                self.cancelled = True

    class Media:
        @staticmethod
        def startup_budget_s(): return .01

        def __init__(self, urls, frame_observer):
            self.camera, self.observer = next(iter(urls)), frame_observer
            self.ready, self.stop_event = set(), threading.Event()
            media.append(self)

        def start(self):
            assert active_reads == 0  # RAP must release before WHEP restarts.
            if len(media) > 1:
                self.observer(self.camera, _payload(int(time.time()*1000)))
                self.ready.add(self.camera)

        def wait_some(self, timeout):
            self.stop_event.wait(timeout)
            return timeout*1000

        def stop(self): self.stop_event.set()

    class State:
        def Read(self, request, timeout=None):
            assert media[0].stop_event.is_set()
            return Call(request, timeout)

    service = Service(allowed=lambda: ['camera'], device_factory=lambda _: _device('camera.front', state=State()),
                      media_factory=Media, media_retry_s=.04)
    service._media_url = lambda *args: 'http://camera/whep'
    try:
        key=service.ensure('camera',pb.TargetRef(instance_id='camera.front',capability='rgb'))
        deadline=time.monotonic()+2
        while len(media)<2 and time.monotonic()<deadline:
            time.sleep(.005)
        assert len(media)==2 and media[1].ready
        assert calls and all(call.cancelled for call in calls) and active_reads==0
        sample=service.store.snapshot([key],timeout_s=.1)[0]
        assert sample.clock_id=='platform.receipt'
        assert isinstance(sample.payload,dict)
    finally:
        service.close()


def test_startup_budget_accounts_for_setup_first_frame_and_retry(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(service_module, 'time', clock)
    media = []

    # One attempt is not just the post-connect watchdog. The first session
    # spends most of the ICE/SDP budget before failing its first-frame
    # watchdog; cleanup and reconnect happen before the retry's own setup.
    first_setup = 6.0
    first_failed = first_setup + _WhepStreams.CONNECT_TIMEOUT_S
    retry_setup = 6.0
    retry_connected = (first_failed + _WhepStreams.CLEANUP_TIMEOUT_S +
                       _WhepStreams.RECONNECT_DELAY_S + retry_setup)
    frame_at = retry_connected + 2.0  # one GOP on the retrying session

    class Media:
        startup_budget_s = _WhepStreams.startup_budget_s

        def __init__(self, urls, frame_observer):
            self.camera = next(iter(urls))
            self.observer = frame_observer
            self.ready = set()
            self.stop_event = threading.Event()
            self.stopped = False
            self.frame_at = frame_at
            media.append(self)

        def start(self):
            pass

        def wait_some(self, timeout):
            target = min(clock.now + timeout, self.frame_at)
            clock.advance(target - clock.now)
            if clock.now >= self.frame_at and not self.ready:
                self.observer(self.camera, _payload(int(clock.time() * 1000)))
                self.ready.add(self.camera)
            return round(timeout * 1000.0, 1)

        def stop(self):
            self.stopped = True
            self.stop_event.set()

    service = Service(allowed=lambda: ['camera'], device_factory=lambda _: _device('camera.front'),
                      media_factory=Media)
    service._media_url = lambda *args: 'http://camera/whep'
    target = pb.TargetRef(instance_id='camera.front', capability='rgb')
    try:
        service.ensure('camera', target)
        deadline = time.monotonic() + 2
        while (not media or not media[0].ready) and time.monotonic() < deadline:
            time.sleep(.01)
        assert media and media[0].ready
        # The old budget (2 * watchdog + delay) would have killed this receiver
        # before the retry finished setup and reached its first frame.
        assert frame_at > 2 * (_WhepStreams.CONNECT_TIMEOUT_S +
                               _WhepStreams.RECONNECT_DELAY_S)
        assert frame_at <= _WhepStreams.startup_budget_s()
        assert _WhepStreams.startup_budget_s() == (
            2 * (_WhepStreams.ICE_GATHER_TIMEOUT_S + _WhepStreams.HTTP_TIMEOUT_S +
                 _WhepStreams.CONNECT_TIMEOUT_S + _WhepStreams.CLEANUP_TIMEOUT_S) +
            _WhepStreams.RECONNECT_DELAY_S)
        assert clock.now >= media[0].frame_at
        assert not media[0].stopped
        assert service.stats['fallbacks'] == 0
        assert service.stats['media_sources'] == 1
    finally:
        service.close()


def test_no_frame_expires_bounded_budget_then_hands_ownership_to_rap(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(service_module, 'time', clock)
    media = []

    class Media:
        startup_budget_s = _WhepStreams.startup_budget_s

        def __init__(self, urls, frame_observer):
            self.ready = set()
            self.stop_event = threading.Event()
            self.stopped = False
            media.append(self)

        def start(self):
            pass

        def wait_some(self, timeout):
            clock.advance(timeout)
            return round(timeout * 1000.0, 1)

        def stop(self):
            self.stopped = True
            self.stop_event.set()

    class Call:
        def __init__(self, frame):
            self.frame = frame
            self.cancelled = False

        def __iter__(self):
            return self

        def __next__(self):
            if self.cancelled or self.frame is None:
                raise StopIteration
            frame, self.frame = self.frame, None
            return frame

        def cancel(self):
            self.cancelled = True

    class State:
        def __init__(self):
            self.reads = 0

        def Read(self, request, context=None, timeout=None):
            assert media and media[0].stopped  # no overlapping WHEP owner
            self.reads += 1
            values = Struct(); values.update({'value': 1})
            return Call(pb.DataFrame(sequence=1, samples=[pb.Sample(
                target=request.targets[0], timestamp_unix_ns=time.time_ns(),
                timestamp_source='header', clock_id='fixture', values=values)]))

    state = State()
    service = Service(allowed=lambda: ['camera'], device_factory=lambda _: _device('camera.front', state=state),
                      media_factory=Media)
    service._media_url = lambda *args: 'http://camera/whep'
    target = pb.TargetRef(instance_id='camera.front', capability='rgb')
    try:
        service.ensure('camera', target)
        deadline = time.monotonic() + 2
        while state.reads == 0 and time.monotonic() < deadline:
            time.sleep(.01)
        assert media and media[0].stopped
        assert service.stats['fallbacks'] == 1
        assert service.stats['fallback_reason'] == 'whep_startup_timeout'
        assert service.stats['fallback_reasons'] == {'whep_startup_timeout': 1}
        # The old watchdog-only budget would have expired here; the derived
        # bound is finite, includes SDP/ICE setup and cleanup, and was consumed.
        assert clock.now >= _WhepStreams.startup_budget_s()
        assert _WhepStreams.startup_budget_s() > (
            2 * (_WhepStreams.CONNECT_TIMEOUT_S + _WhepStreams.RECONNECT_DELAY_S))
        assert state.reads >= 1  # RAP started only after WHEP was stopped
        assert not service.media
    finally:
        service.close()


def test_retirement_during_startup_wait_stops_only_that_source():
    media = {}
    entered = threading.Event()

    class Media:
        def __init__(self, urls, frame_observer):
            self.camera = next(iter(urls))
            self.observer = frame_observer
            self.ready = set()
            self.stop_event = threading.Event()
            self.stopped = False
            media[self.camera] = self

        def startup_budget_s(self):
            return 8.4

        def start(self):
            if self.camera == 'camera.front':
                self.observer(self.camera, _payload(int(time.time() * 1000)))
                self.ready.add(self.camera)

        def wait_some(self, timeout):
            entered.set()
            self.stop_event.wait(timeout)
            return round(timeout * 1000.0, 1)

        def stop(self):
            self.stopped = True
            self.stop_event.set()

    class State:
        def __init__(self):
            self.reads = 0

        def Read(self, request, context=None, timeout=None):
            self.reads += 1
            raise AssertionError('retired WHEP source must not open RAP')

    state = State()
    service = Service(allowed=lambda: ['camera'],
                      device_factory=lambda _: _device('camera.front', 'camera.side', state=state),
                      media_factory=Media)
    service._media_url = lambda key, cap: f'http://camera/{key.instance}'
    front = pb.TargetRef(instance_id='camera.front', capability='rgb')
    side = pb.TargetRef(instance_id='camera.side', capability='rgb')
    try:
        service.ensure('camera', front)
        side_key = service.ensure('camera', side)
        deadline = time.monotonic() + 2
        while (set(media) != {'camera.front', 'camera.side'} or not entered.is_set()) \
                and time.monotonic() < deadline:
            time.sleep(.01)
        assert set(media) == {'camera.front', 'camera.side'}
        assert entered.is_set()
        side_worker = service.workers[side_key]
        with service.lock:
            service.source_requested[side_key] = time.monotonic() - 60
        began = time.monotonic()
        service.retire_source(side_key)
        assert time.monotonic() - began < 1
        assert media['camera.side'].stopped
        assert not media['camera.front'].stopped
        assert not side_worker.is_alive()
        assert service.stats['fallbacks'] == 0
        assert state.reads == 0
    finally:
        service.close()


def test_startup_timeout_does_not_open_rap_while_whep_stop_is_unconfirmed(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(service_module, 'time', clock)
    media = []

    class Media:
        def __init__(self, urls, frame_observer):
            self.ready = set()
            self.stop_event = threading.Event()
            self.stop_calls = 0
            media.append(self)

        def startup_budget_s(self):
            return .3

        def start(self):
            pass

        def wait_some(self, timeout):
            clock.advance(timeout)
            return round(timeout * 1000.0, 1)

        def stop(self):
            self.stop_calls += 1
            return False  # owner not proven gone

    class State:
        reads = 0

        def Read(self, request, context=None, timeout=None):
            State.reads += 1
            raise AssertionError('RAP must not start over a live WHEP owner')

    service = Service(allowed=lambda: ['camera'],
                      device_factory=lambda _: _device('camera.front', state=State()),
                      media_factory=Media)
    service._media_url = lambda *args: 'http://camera/whep'
    target = pb.TargetRef(instance_id='camera.front', capability='rgb')
    try:
        key = service.ensure('camera', target)
        worker = service.workers[key]
        deadline = time.monotonic() + 2
        while worker.is_alive() and time.monotonic() < deadline:
            time.sleep(.01)
        assert not worker.is_alive()
        assert media and media[0].stop_calls == 1
        assert State.reads == 0
        assert service.stats['fallback_reason'] == 'whep_stop_unconfirmed'
        # Keep the owner registered so retire/close can retry the stop.
        assert service.media.get(key) is media[0]
    finally:
        service.close()


def test_startup_exception_survives_media_stop_failure_without_opening_rap():
    media = []

    class Media:
        def __init__(self, urls, frame_observer):
            self.ready = set()
            self.stop_event = threading.Event()
            self.stop_calls = 0
            media.append(self)

        def start(self):
            raise RuntimeError('setup exploded')

        def wait_some(self, timeout):
            return round(timeout * 1000.0, 1)

        def stop(self):
            self.stop_calls += 1
            if self.stop_calls == 1:
                raise OSError('stop failed')
            self.stop_event.set()  # later close can still clean up

    class State:
        reads = 0

        def Read(self, request, context=None, timeout=None):
            State.reads += 1
            raise AssertionError('RAP must not start over a live WHEP owner')

    service = Service(allowed=lambda: ['camera'],
                      device_factory=lambda _: _device('camera.front', state=State()),
                      media_factory=Media)
    service._media_url = lambda *args: 'http://camera/whep'
    target = pb.TargetRef(instance_id='camera.front', capability='rgb')
    try:
        key = service.ensure('camera', target)
        worker = service.workers[key]
        deadline = time.monotonic() + 2
        while worker.is_alive() and time.monotonic() < deadline:
            time.sleep(.01)
        assert not worker.is_alive()
        assert media and media[0].stop_calls == 1
        assert State.reads == 0
        assert service.stats['fallback_reason'] == 'whep_stop_unconfirmed'
        assert 'setup exploded' in service.stats['fallback_detail']
        assert 'stop failed' in service.stats['fallback_detail']
        assert service.media.get(key) is media[0]
    finally:
        service.close()


def test_whep_stop_reports_confirmation_only_after_receiver_thread_exits():
    media = _WhepStreams({}, retain_frames=False)
    release = threading.Event()

    def receive():
        release.wait(2)
        media.stopped_event.set()

    thread = threading.Thread(target=receive, daemon=True)
    media.thread = thread
    thread.start()
    try:
        assert media.stop(timeout=.01) is False
        assert media.stop_event.is_set()
        release.set()
        thread.join(1)
        assert not thread.is_alive()
        assert media.stop(timeout=1) is True
    finally:
        release.set()
        thread.join(1)


@pytest.mark.parametrize('progress,confirmed', [(True, True), (False, True), (False, False)])
def test_ready_whep_requires_continued_frames_before_retaining_ownership(monkeypatch, progress, confirmed):
    """A once-ready receiver cannot trap consumers in an endless reconnect loop."""
    clock = _Clock()
    monkeypatch.setattr(service_module, 'time', clock)
    media = []
    reads = []

    class Stop(threading.Event):
        ticks = 0

        def wait(self, timeout=None):
            if self.is_set():
                return True
            clock.advance(2)
            self.ticks += 1
            if progress:
                media[0].emit()
            if self.ticks == 4:
                self.set()
            return self.is_set()

    stop = Stop()

    class Media:
        def __init__(self, urls, frame_observer):
            self.camera = next(iter(urls))
            self.observer = frame_observer
            self.ready = set()
            self.stopped = False
            media.append(self)

        def emit(self):
            self.observer(self.camera, _payload(int(clock.time() * 1000)))

        def start(self):
            self.emit()
            self.ready.add(self.camera)

        def stop(self):
            self.stopped = confirmed
            return confirmed

    class State:
        def Read(self, request, **kwargs):
            assert media[0].stopped
            reads.append(request)
            stop.set()
            class Call:
                def __iter__(self): return iter(())
                def cancel(self): pass
            return Call()

    service = Service(allowed=lambda: ['camera'], device_factory=lambda _: _device('camera.front', state=State()), media_factory=Media)
    service._media_url = lambda *args: 'http://camera/whep'
    try:
        service.device('camera')
        from observations.store import SourceKey
        key = SourceKey('camera', 'camera.front', 'rgb')
        epoch = service.store.begin(key)
        service._source(key, epoch, _description('camera.front').capabilities[0], stop)
        if progress:
            assert not reads and service.stats['fallbacks'] == 0
        elif confirmed:
            assert len(reads) == 1
            assert service.stats['fallback_reason'] == 'whep_stream_stalled'
            assert not service.media
        else:
            assert not reads
            assert service.stats['fallback_reason'] == 'whep_stop_unconfirmed'
            assert service.media[key] is media[0]
    finally:
        stop.set()
        service.close()
