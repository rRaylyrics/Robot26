"""Recording floors negotiated only from declared RAP capabilities."""
from __future__ import annotations
import uuid
from google.protobuf.json_format import MessageToDict


QUALITY_LEVELS = ('preview', 'standard', 'high')


class RecordingQuality:
    def __init__(self, transport, instance, minimum, description, address=None):
        self.transport, self.instance, self.minimum = transport, instance, minimum
        self.token = 'platform-record-' + uuid.uuid4().hex
        self.description = description
        self.dimensions = {}
        self.acquired = False
        self.address = address

    @classmethod
    def discover(cls, transport, policy, *, address=None):
        describe = getattr(transport, 'describe', None)
        if not callable(describe):
            return None
        try:
            description = describe()
        except Exception:
            # Standalone WHEP recording can exist without a RAP control plane.
            # A previously declared quality owner must still fail closed.
            known = vars(transport).get('_native_description')
            if known is not None and any(c.capability == 'acquire_recording_quality'
                                         for c in known.capabilities):
                raise
            return None
        from google.protobuf.message import Message
        if not isinstance(description, Message):
            return None  # compatibility test stubs do not have a native description
        caps = {(c.instance_id, c.capability) for c in description.capabilities}
        owners = [instance for instance, cap in caps if cap == 'acquire_recording_quality'
                  and (instance, 'release_recording_quality') in caps]
        if not owners:
            return None
        if len(owners) != 1:
            raise ValueError('recording quality owner is ambiguous')
        minimum = {'high': 'high', 'low': 'preview'}.get(policy.get('quality'), 'standard')
        owner = owners[0]
        if any(c.instance_id == owner and c.capability == 'render_quality'
               and c.definition.kind == 'state' for c in description.capabilities):
            from cerebellum_robot.rap_protocol import rap_pb2 as pb
            target = pb.TargetRef(instance_id=owner, capability='render_quality')
            frame = transport._once(transport.state.Read, [target], 3)
            sample = next((s for s in frame.samples if s.target == transport._tx_target(target)), None)
            settings = MessageToDict(sample.values).get('settings', {}) if sample is not None else {}
            maximum = settings.get('maximum') if isinstance(settings, dict) else None
            if maximum not in QUALITY_LEVELS:
                raise RuntimeError('RAP simulation render ceiling is unavailable')
            # Archive at the best permitted preset without modifying the device policy.
            minimum = min(minimum, maximum, key=QUALITY_LEVELS.index)
        return cls(transport, owner, minimum, description, address)

    def _prepare_media(self, result):
        from cerebellum_robot import platform_observations as pool
        native = result.get('minimum_dimensions')
        if self.address and native and pool.configured():
            pool.prepare_media(self.address, native, timeout=10)

    def _execute(self, capability, action):
        terminal, _, _ = self.transport.execute([dict(instance_id=self.instance,
            capability=capability, action=action)], timeout=30)
        if terminal.status != 'succeeded':
            raise RuntimeError(terminal.error or 'RAP recording quality negotiation failed')
        return MessageToDict(terminal.result, preserving_proto_field_name=True)

    def acquire(self):
        result = self._execute('acquire_recording_quality', dict(token=self.token, minimum=self.minimum))
        self.acquired = True
        self._prepare_media(result)
        from cerebellum_robot.rap_transport import camera_targets
        native = result.get('minimum_dimensions', {})
        for slot, target in camera_targets(self.description).items():
            actual = self.transport._tx_target(target)
            if actual.instance_id in native:
                self.dimensions[slot.removeprefix('camera_')] = native[actual.instance_id]
        return result

    def accepts(self, camera, frame):
        minimum = self.dimensions.get(camera)
        if minimum is None:
            return False
        return all(isinstance(frame.get(key), (int, float)) and frame[key] >= minimum[key]
                   for key in ('width', 'height'))

    def release(self):
        if self.acquired:
            result = self._execute('release_recording_quality', dict(token=self.token))
            self.acquired = False
            self._prepare_media(result)
