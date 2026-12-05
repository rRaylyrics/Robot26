"""Atomic simulation frame groups from the resident observation pool.

Pixels and state originate in one native owner-thread acquisition. This never
opens a feature-private RAP connection or pairs preview receipt timestamps.
"""
import base64
import hashlib
import math
import threading
import weakref

from google.protobuf.json_format import MessageToDict
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import camera_targets
from .store import ObservationError

_lock = threading.RLock()
_leases = weakref.WeakKeyDictionary()


def discover(service, address):
    choices = [cap for cap in service.describe(address).capabilities
               if cap.definition.kind == 'observation' and
               MessageToDict(cap.definition.semantics).get('payload') == 'simulation_synchronized_frame']
    if len(choices) > 1:
        raise ObservationError('ambiguous_native_recording_source')
    return choices[0] if choices else None


class Frames:
    def __init__(self, service, address, cap):
        self.service, self.address = service, address
        self.stop_event = threading.Event()
        self.closed = False
        self.cursor = None
        self.last = None
        self.sequence = 0
        description = service.describe(address)
        self.slots = {t.instance_id: slot.removeprefix('camera_')
                      for slot, t in camera_targets(description).items()}
        connection = getattr(service.device(address).state, 'c', None)
        for alias, actual in getattr(connection, 'aliases', {}).items():
            if alias in self.slots:
                self.slots[actual] = self.slots[alias]
        native_description = service.device(address).state.RawDescription()
        if native_description is None:
            raise ObservationError('native_recording_requires_device_semantics')
        self.sides = {d.instance_id: MessageToDict(d.semantics).get('side')
                      for d in native_description.devices if d.type == 'arm'}
        with _lock:
            self.key = service.ensure(address, pb.TargetRef(instance_id=cap.instance_id,
                capability=cap.capability), rate_hz=30)
            counts = _leases.setdefault(service, {})
            counts[self.key] = counts.get(self.key, 0)+1

    def request_stop(self):
        self.stop_event.set()

    def close(self):
        self.request_stop()
        with _lock:
            if self.closed:
                return
            self.closed = True
            counts = _leases.get(self.service, {})
            count = counts.get(self.key, 1)-1
            if count:
                counts[self.key] = count
            else:
                counts.pop(self.key, None)
                self.service.retire_source(self.key)

    def take(self):
        self.service.touch(self.address, [self.key], rate_hz=30)
        sample, = self.service.store.snapshot([self.key], max_age_s=.75, timeout_s=.25,
            after={self.key: self.cursor} if self.cursor else None,
            # The immutable group is archived directly with original JPEGs
            # and native values. Do not duplicate images into state leases.
            retain_consumed=False)
        self.cursor = sample.identity
        value = MessageToDict(pb.Sample.FromString(sample.payload).values)
        clock = value['clock']
        step, dt, stamp = clock['physics_step'], clock['physics_dt_s'], clock['simulation_time_s']
        if (isinstance(step, bool) or not isinstance(step, (float, int)) or step < 0 or step != int(step)
                or not isinstance(dt, (float, int)) or not math.isfinite(dt) or dt <= 0
                or not math.isfinite(stamp) or abs(step*dt-stamp) > 1e-8 or not clock.get('episode_id')):
            raise ObservationError('invalid_native_exposure_clock')
        identity = (clock['episode_id'], int(step))
        if self.last == identity:
            return None
        if self.last and self.last[0] == identity[0] and identity[1] < self.last[1]:
            raise ObservationError('native_exposure_clock_regressed')
        images, pixels = {}, {}
        for image in value['images']:
            slot = self.slots.get(image['target']['instance_id'])
            if not slot or slot in images or image.get('simulation_clock') != clock:
                raise ObservationError('native_camera_clock_mismatch')
            geometry = image.get('geometry') or {}
            if geometry.get('available') and (geometry.get('simulation_step') != step
                    or geometry.get('episode_id') != clock['episode_id']):
                raise ObservationError('native_camera_geometry_clock_mismatch')
            data = base64.b64decode(image['data'], validate=True)
            if not data:
                raise ObservationError('empty_native_recording_image')
            filename = f'camera_{slot}.jpg'
            images['camera_'+slot] = {**{k: v for k, v in image.items() if k != 'data'},
                'file': filename, 'byte_length': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
                'timestamp_unix_ms': int(image['timestamp_unix_ns'])//1_000_000,
                'timestamp_source': 'native_completed_render'}
            pixels[filename] = data
        if not images or set(images) != {'camera_'+slot for slot in self.slots.values()}:
            raise ObservationError('incomplete_native_recording_group')
        legacy, state_ids = {}, set()
        for state in value['states']:
            target = state['target']['instance_id']
            if target in state_ids or target not in self.sides:
                raise ObservationError('invalid_native_state_group')
            state_ids.add(target)
            if state['values'].get('simulation_step') != step:
                raise ObservationError('native_state_clock_mismatch')
            side = self.sides.get(state['target']['instance_id'])
            if side in ('left', 'right'):
                legacy[side] = state['values']
        if state_ids != set(self.sides):
            raise ObservationError('incomplete_native_state_group')
        previous = self.last
        self.last = identity
        self.sequence += 1
        wall_ms = int(value['timestamp_unix_ns'])//1_000_000
        applied = value.get('applied_action')
        command_ms = (int(applied['completed_unix_ns'])//1_000_000
            if applied and applied['episode_id'] == clock['episode_id'] and applied['physics_step'] == step else wall_ms)
        missing = (max(0, (int(step)-previous[1])//int(clock['decimation'])-1)
                   if previous and previous[0] == identity[0] else 0)
        meta = dict(schema='cerebellum-native-simulation-sample-v1', sequence=self.sequence,
            timestamp_unix_ms=wall_ms, images=images, simulation_clock=clock,
            capture_id=value['capture_id'], native_states=value['states'], applied_action=applied,
            source_sample_id=sample.identity, source_epoch=sample.epoch,
            state=dict(timestamp_unix_ms=wall_ms, backend='rap', busy=False, **legacy),
            alignment=dict(quality='native_physics_step', physics_step=step, episode_id=clock['episode_id'],
                           missing_control_frames=missing), pixel_source='native_synchronized_capture')
        return dict(kind='native_simulation', sequence=self.sequence, bucket_ms=wall_ms,
            source_timestamp_ms=command_ms, clock_id=value['clock_id'], images=pixels,
            meta=meta, consumed=[], pixels=len(pixels), size_bytes=sum(map(len, pixels.values()))+4096)
