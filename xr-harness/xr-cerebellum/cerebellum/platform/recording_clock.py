"""Task time from a declared native clock, consumed through the shared pool.

The clock journal describes actual world progress. It is NOT an exposure clock
for WHEP pixels: those retain their original timestamps and transport identity.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import threading
import time

from google.protobuf.json_format import MessageToDict
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from observations.store import ObservationError

_owners = {}
_lock = threading.Lock()


def _write(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    os.replace(temporary, path)


def discover(service, address):
    choices = []
    for cap in service.describe(address).capabilities:
        rule = MessageToDict(cap.definition.semantics).get('recording_clock', {})
        if rule.get('kind') == 'simulation' and rule.get('unit') == 's':
            if cap.definition.kind != 'state' or not all(
                    isinstance(rule.get(k), str) and rule[k] for k in ('time_field', 'epoch_field')):
                raise ValueError('invalid recording clock declaration')
            choices.append((cap, rule))
    if len(choices) > 1:
        raise ValueError('ambiguous recording clock declaration')
    return choices[0] if choices else None


class Clock:
    def __init__(self, service, address, cap, rule, package_dir, started_ms):
        self.service, self.address, self.rule = service, address, rule
        self.path = Path(package_dir)
        self.started_ms = started_ms
        self.wall_origin, self.mono_origin = time.time()*1000, time.monotonic()
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.closed = False
        self.origin = self.position = self.epoch = self.last = None
        self.elapsed_s = 0.
        self.error = ''
        self.fatal = False
        self.count = 0
        self.journal = None
        # Admission waits only for the small shared state sample. Never subscribe
        # to RGB or extrapolate using requested time_scale.
        deadline = time.monotonic()+1.5
        while True:
            try:
                self.key = service.ensure(address, pb.TargetRef(
                    instance_id=cap.instance_id, capability=cap.capability),
                    timeout=max(.001, deadline-time.monotonic()), rate_hz=10)
                sample, = service.store.snapshot([self.key], max_age_s=.25,
                    timeout_s=min(.25, max(0., deadline-time.monotonic())))
                break
            except ObservationError as exc:
                if exc.code not in ('missing_source', 'source_unavailable',
                        'stale_or_no_new_sample', 'source_refreshing', 'device_refreshing') or time.monotonic() >= deadline:
                    raise
                # A concurrent resident refresh can retire a just-ensured
                # source. Reattach before the task can move, not after losing
                # its origin. No RAP Write or model action is retried here.
                time.sleep(.01)
        self.journal = (self.path/'recording_clock.jsonl').open('w', encoding='utf-8')
        try:
            self.accept(sample)
            self.persist()
        except Exception:
            self.journal.close()
            raise
        self.thread = threading.Thread(target=self.run, daemon=True, name='recording-clock')
        self.thread.start()

    def accept(self, sample):
        with self.lock:
            if self.closed or self.fatal or (self.last and sample.identity == self.last.identity):
                return
            value = MessageToDict(pb.Sample.FromString(sample.payload).values)
            position, epoch = value.get(self.rule['time_field']), value.get(self.rule['epoch_field'])
            if (isinstance(position, bool) or not isinstance(position, (int, float))
                    or not math.isfinite(position) or position < 0 or not isinstance(epoch, str) or not epoch):
                raise ValueError('invalid native recording clock sample')
            if self.origin is None:
                self.origin = self.position = float(position)
                self.epoch = epoch
            elif epoch != self.epoch:
                # A new task may reset an already terminal environment before
                # its first motion. A reset after world progress is a segment
                # boundary, never a clock value to silently add to this task.
                if self.elapsed_s > 1e-9:
                    self.fatal = True
                    raise ValueError('recording clock episode changed after progress')
                self.origin = self.position = float(position)
                self.epoch = epoch
            elif position < self.position - 1e-9:
                self.fatal = True
                raise ValueError('native recording clock regressed')
            self.position = float(position)
            self.elapsed_s = max(0., self.position-self.origin)
            self.last = sample
            self.error = ''
            self.count += 1
            row = dict(received_at_unix_ms=self.wall_origin+(sample.received_mono-self.mono_origin)*1000,
                       elapsed_ms=self.elapsed_s*1000, simulation_time_s=self.position,
                       episode_id=epoch, sample_id=sample.identity,
                       source_timestamp_ns=sample.timestamp_ns, source_clock_id=sample.clock_id)
            self.journal.write(json.dumps(row)+'\n')
            self.journal.flush()

    def snapshot(self):
        with self.lock:
            stale = not self.closed and (self.last is None or time.monotonic()-self.last.received_mono > 1.)
            return dict(kind='simulation', unit='s', status='unavailable' if self.error or stale else 'ready',
                        holding_last_sample=bool(stale or self.error) and self.last is not None
                                            and not self.fatal and not self.closed,
                        elapsed_s=self.elapsed_s, episode_id=self.epoch,
                        origin_simulation_time_s=self.origin, simulation_time_s=self.position,
                        error=self.error or ('native clock stale' if stale else ''),
                        frozen=self.closed, samples=self.count, source=dict(
                            instance=self.key.instance, capability=self.key.capability),
                        journal='recording_clock.jsonl',
                        stop_boundary=getattr(self, 'boundary', None),
                        video_time_basis='wall',
                        exposure_alignment='not established by clock receipt samples')

    def persist(self):
        _write(self.path/'recording_clock.json', self.snapshot())

    def run(self):
        while not self.stop.is_set():
            try:
                self.service.touch(self.address, [self.key], rate_hz=10)
                sample, = self.service.store.snapshot([self.key], max_age_s=.5, timeout_s=.25,
                    after={self.key: self.last.identity} if self.last else None)
                if self.stop.is_set():
                    break
                self.accept(sample)
            except Exception as exc:
                if self.stop.is_set():
                    break
                # Waiting for the next distinct physics sample is normal. snapshot()
                # checks the age of the last receipt independently of this poll.
                if not (isinstance(exc, ObservationError) and exc.code == 'stale_or_no_new_sample'):
                    with self.lock:
                        self.error = str(exc)
                if self.fatal:
                    break
                self.stop.wait(.05)

    def freeze(self, *, final_fence=True, missing_boundary=False):
        self.stop.set()
        # Called while motion admission is still held, after quiescence. Two
        # subsequent shared samples fence a read already in flight at stop.
        # Failure is explicit; never read a final counter after the next task.
        with self.lock:
            if self.closed:
                return self.snapshot()
            cursor = self.last.identity if self.last else None
            try:
                for _ in range(2 if final_fence else 0):
                    # A slow simulator can take over a second to publish a
                    # fresh clock sample. Give each distinct receipt its own
                    # bounded wait while the stop admission fence is held.
                    self.service.touch(self.address, [self.key], rate_hz=10)
                    sample, = self.service.store.snapshot([self.key], max_age_s=.5,
                        timeout_s=2.0,
                        after={self.key: cursor} if cursor else None)
                    self.accept(sample)
                    cursor = sample.identity
            except Exception as exc:
                self.error = 'final native clock unavailable: '+str(exc)
            if missing_boundary:
                self.error = 'recording closed without a native clock stop boundary'
            self.boundary = 'quiesced_final_sample' if final_fence else 'last_measured_sample'
            self.closed = True
            if self.journal:
                self.journal.close()
            self.persist()
            return self.snapshot()


def start(ctx):
    from cerebellum_robot.platform_observations import configured, local_service
    if not configured():
        return
    service = local_service()
    if service is None:
        raise RuntimeError('recording clock requires resident observation pool')
    # Establish the device's declared time domain before handling read errors;
    # a physical device connection failure must not turn its timer blue.
    description = service.describe(ctx['motion_addr'])
    simulation = any(d.type == 'simulation' for d in description.devices)
    with _lock:
        for key, (_, owner) in list(_owners.items()):
            if isinstance(owner, dict) or owner.closed:
                _owners.pop(key, None)
    try:
        found = discover(service, ctx['motion_addr'])
        if found is None:
            if simulation:
                raise ValueError('simulation does not declare a supported recording clock')
            return  # Physical/legacy device: preserve its existing wall clock.
        cap, rule = found
        simulation = True
        clock = Clock(service, ctx['motion_addr'], cap, rule, ctx['package_dir'], ctx['started_ms'])
    except Exception as exc:
        if not simulation:
            raise
        # Recording metadata failure must not retry or abort executed motion.
        ctx['recording_clock'] = dict(kind='simulation', status='unavailable',
                                      elapsed_s=0., error=str(exc))
        _write(Path(ctx['package_dir'])/'recording_clock.json', ctx['recording_clock'])
        with _lock:
            _owners[ctx['task_id']] = (ctx['recording_generation'], ctx['recording_clock'])
        return
    ctx['_clock_owner'] = clock
    with _lock:
        _owners[ctx['task_id']] = (ctx['recording_generation'], clock)


def snapshot(task_id):
    with _lock:
        item = _owners.get(task_id)
    return (dict(item[1]) if isinstance(item[1], dict) else item[1].snapshot()) if item else None


def freeze(ctx, *, missing_boundary=False):
    owner = ctx.pop('_clock_owner', None)
    if owner:
        ctx['recording_clock'] = owner.freeze(
            final_fence=bool(ctx.get('clock_final_fence', True)) and not missing_boundary,
            missing_boundary=missing_boundary)
    value = ctx.get('recording_clock') or {}
    if value.get('status') == 'unavailable':
        error = 'recording clock: '+str(value.get('error') or 'unavailable')
        errors = ctx.setdefault('freeze_errors', [])
        if error not in errors:
            errors.append(error)
    # Keep the immutable final value for the closing run's last status tick.
    # A subsequent recording prunes closed entries, bounding the registry.


def metadata(package_dir):
    try:
        value = json.loads((Path(package_dir)/'recording_clock.json').read_text())
        return value if value.get('kind') == 'simulation' else None
    except (OSError, ValueError, AttributeError):
        return None


def duration_fields(package_dir, wall_duration_s):
    clock = metadata(package_dir)
    if clock is None:
        return dict(duration_s=round(wall_duration_s, 3))
    if not clock.get('frozen'):
        clock = {**clock, 'status': 'unavailable', 'error': 'native clock was not sealed at stop'}
    return dict(duration_s=round(clock['elapsed_s'], 6) if clock['status'] == 'ready' else None,
                wall_duration_s=round(wall_duration_s, 3), time_basis='simulation', recording_clock=clock)


def replay_metadata(package_dir):
    value = metadata(package_dir)
    if value is None:
        return None
    anchors = []
    try:
        with (Path(package_dir)/'recording_clock.jsonl').open() as source:
            for line in source:
                row = json.loads(line)
                anchors.append([row['received_at_unix_ms'], row['elapsed_ms']])
    except (OSError, ValueError, KeyError):
        return {**value, 'anchors': [], 'status': 'unavailable'}
    return {**value, 'anchors': anchors,
            'presentation_alignment': ('native_physics_step' if value.get('exposure_alignment') == 'native_physics_step'
                                       else 'last measured counter at receipt; not native image exposure')}
