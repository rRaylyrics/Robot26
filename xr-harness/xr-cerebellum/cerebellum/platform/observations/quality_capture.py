"""On-demand native camera collections, separate from continuous preview sources."""
from __future__ import annotations

import base64
import io
import hashlib
import threading
import time
from types import SimpleNamespace

from google.protobuf.json_format import MessageToDict
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import camera_targets
from .store import ObservationError, SourceKey


def collection(description):
    # The collection is a read contract, independent of render-quality actions.
    # Physical Desktop declares it too; gating on a simulation-only control
    # forced physical model reads through a less reliable preview transport.
    groups = {d.instance_id for d in description.devices if d.type == 'camera_group'}
    choices = [c for c in description.capabilities if c.instance_id in groups
               and c.definition.kind == 'observation'
               and MessageToDict(c.definition.semantics).get('payload') == 'image_collection']
    if len(choices) > 1:
        raise ObservationError('ambiguous_camera_collection')
    return choices[0] if choices else None


def acquire(service, address, cap, timeout, state_targets=(), *, extra_cameras=()):
    arrived = time.monotonic()
    deadline = arrived + timeout
    device = service.device(address)
    state_targets = tuple(state_targets)
    if len(state_targets) > 32 or len({(t.instance_id,t.capability) for t in state_targets}) != len(state_targets):
        raise ObservationError('invalid_state_targets')
    for target in state_targets:
        if service._capability(address,target,timeout).definition.kind != 'state':
            raise ObservationError('invalid_state_targets')
    extra_targets = (*extra_cameras, *state_targets)
    suffix = hashlib.sha256(repr([(t.instance_id,t.capability) for t in extra_targets]).encode()).hexdigest() if extra_targets else ''
    key = SourceKey(address, cap.instance_id, cap.capability, 'capture:' + suffix if suffix else '')
    with service.lock:
        owner = service.quality_captures.get(key)
        if owner is None or owner.device is not device or owner.stop.is_set():
            if len(service.source_stops) >= service.source_limit or sum(
                    k.connection == address for k in service.source_stops) >= service.device_source_limit:
                raise ObservationError('source_capacity')
            owner = SimpleNamespace(device=device, lock=threading.Lock(), stop=threading.Event(),
                                    epoch=service.store.begin(key), sample=None, completed_at=0., state_samples=())
            service.quality_captures[key] = owner
            service.source_stops[key] = owner.stop
        service.source_requested[key] = arrived
        admission = service.admissions[address]
    if not owner.lock.acquire(timeout=max(0., deadline-time.monotonic())):
        raise ObservationError('capture_busy')
    try:
        if (owner.sample is not None and owner.completed_at >= arrived
                and all(service.store.sample_state(value) == 'active' for value in (owner.sample,*owner.state_samples))):
            return (owner.sample, *owner.state_samples) if extra_targets else owner.sample
        with service.lock:
            if owner.stop.is_set() or service.devices.get(address) is not device:
                raise ObservationError('source_replaced')
        request = pb.ReadRequest(mode=pb.ONCE, targets=[pb.TargetRef(
            instance_id=cap.instance_id, capability=cap.capability), *extra_targets], max_age_ms=0)
        with admission.poll(owner.stop):
            remaining = deadline-time.monotonic()
            if remaining <= 0: raise ObservationError('capture_deadline')
            call = device.state.Read(request, timeout=remaining)
            with service.lock:
                service.calls[key] = call
                service.stats['upstream_reads'] += 1
            try:
                frame = next(call)
            finally:
                call.cancel()
                with service.lock:
                    if service.calls.get(key) is call: service.calls.pop(key, None)
        expected = [(t.instance_id,t.capability) for t in request.targets]
        indexed = {(v.target.instance_id,v.target.capability):v for v in frame.samples}
        if len(frame.samples) != len(expected) or set(indexed) != set(expected):
            raise ObservationError('invalid_camera_collection')
        item = indexed[expected[0]]
        payload = item.SerializeToString()
        with service.lock:
            if owner.stop.is_set() or service.devices.get(address) is not device:
                raise ObservationError('source_replaced')
            sample = service.store.publish(key, owner.epoch, payload,
                timestamp_ns=item.timestamp_unix_ns, clock_id=item.clock_id,
                timestamp_source=item.timestamp_source, size=len(payload))
            state_samples = []
            for target in extra_targets:
                state_key = SourceKey(address, target.instance_id, target.capability, 'capture:' + suffix)
                current = service.store.sources.get(state_key)
                if current is None:
                    if len(service.source_stops) >= service.source_limit or sum(k.connection == address for k in service.source_stops) >= service.device_source_limit:
                        raise ObservationError('source_capacity')
                    epoch = service.store.begin(state_key)
                    service.source_stops[state_key] = owner.stop
                else:
                    epoch = current.epoch
                service.source_requested[state_key] = time.monotonic()
                value = indexed[(target.instance_id,target.capability)]
                data = value.SerializeToString()
                selected = service.store.publish(state_key,epoch,data,timestamp_ns=value.timestamp_unix_ns,
                    clock_id=value.clock_id,timestamp_source=value.timestamp_source,size=len(data))
                if selected is None: raise ObservationError('source_replaced')
                state_samples.append(selected)
        if sample is None: raise ObservationError('source_replaced')
        owner.sample, owner.state_samples, owner.completed_at = sample, tuple(state_samples), time.monotonic()
        return (sample, *owner.state_samples) if extra_targets else sample
    except Exception as exc:
        service.store.fail(key, owner.epoch, str(exc))
        raise
    finally:
        owner.lock.release()


def paired_jpeg(service, address, *, timeout, state_targets, width, quality):
    """Use the declared collection's member JPEGs when one Read proves co-capture."""
    from PIL import Image

    started = time.monotonic()
    deadline = started + timeout
    description = service.describe(address, timeout)
    group = collection(description)
    slots = camera_targets(description)
    if (group is None and width) or set(slots) != {'camera_front', 'camera_left', 'camera_right'}:
        return None
    cameras = list(slots.values())
    if group is not None:
        members = MessageToDict(group.definition.semantics).get('members') or []
        if {(t.instance_id, t.capability) for t in cameras} != {
                (m.get('instance_id'), m.get('capability')) for m in members}:
            return None
    declarations = {(c.instance_id, c.capability): c for c in description.capabilities}
    caps = [declarations.get((t.instance_id, t.capability)) for t in cameras]
    if any(cap is None or MessageToDict(cap.definition.semantics).get('encoding') != 'jpeg'
           for cap in caps):
        return None
    samples = acquire(service, address, caps[0], max(.001, deadline-time.monotonic()),
                      state_targets, extra_cameras=cameras[1:])
    selected = time.monotonic()
    with service.store.condition:
        if any(service.store.sample_state(sample) != 'active' for sample in samples):
            raise ObservationError('source_replaced')
        if any(sample.timestamp_ns <= 0 or time.time_ns()-sample.timestamp_ns > 500_000_000 for sample in samples):
            return None
        stamps = [sample.timestamp_ns for sample in samples]
        # Native camera exposures can be staggered on the device clock. Use
        # the same 100 ms pairing bound as the resident RGB capture path.
        if (samples[0].clock_id in ('', 'platform.receipt')
                or len({sample.clock_id for sample in samples}) != 1
                or max(stamps) - min(stamps) > (0 if width else 100_000_000)):
            return None
        service.store._remember_consumed(samples[len(cameras):])
    images, metadata = {}, {}
    for name, sample in zip(slots, samples):
        item = pb.Sample.FromString(sample.payload)
        if item.encoding != 'jpeg' or not item.data.startswith(b'\xff\xd8\xff'):
            return None

        def encode(_, sample=sample, item=item):
            with Image.open(io.BytesIO(item.data)) as image:
                with service._conversion(sample, image.width, image.height, copies=3):
                    size = (width, max(1, round(image.height * width / image.width)))
                    output = io.BytesIO()
                    image.convert('RGB').resize(size, Image.Resampling.BICUBIC).save(
                        output, format='JPEG', quality=quality)
                    return output.getvalue()

        data = item.data
        if width:
            data = service.store.derive(sample, ('model_jpeg_width', width, quality), encode,
                wait_s=service.conversion_wait_s, cancel=lambda: service._conversion_cancelled(sample))
        images[name] = base64.b64encode(data).decode('ascii')
        metadata[name] = dict(frame_id=sample.identity, instance=sample.source.instance,
            capability='rgb', clock_id=sample.clock_id, timestamp_source=sample.timestamp_source,
            timestamp_unix_ms=sample.timestamp_ns//1_000_000)
    frame = pb.DataFrame(sequence=1, emitted_at_unix_ns=time.time_ns())
    for sample in samples[len(cameras):]:
        state = pb.Sample.FromString(sample.payload)
        state.frame_id = sample.identity
        frame.samples.append(state)
    return dict(jpeg_views=images, metadata=metadata, capture_source='native_paired_jpeg',
        alignment_quality='source_clock', timestamp_unix_ms=samples[0].timestamp_ns//1_000_000,
        state_frame=base64.b64encode(frame.SerializeToString()).decode('ascii'),
        capture_timing={'cache_select_ms': (selected-started)*1000,
                        'jpeg_prepare_ms': (time.monotonic()-selected)*1000})


def rgb(service, address, cap, *, timeout, state_targets):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return _rgb(service, address, cap, timeout=max(.001, deadline-time.monotonic()), state_targets=state_targets)
        except ObservationError as exc:
            # A delayed network response is never a usable model observation.
            # Acquire again within the caller's original deadline instead of
            # letting one old response trip the task's exponential backoff.
            if exc.code not in ('stale_source_timestamp', 'stale_or_no_new_sample') or time.monotonic() >= deadline:
                raise


def _rgb(service, address, cap, *, timeout, state_targets):
    # Images and requested state come from ONE native acquisition. Waiting for
    # independently polled state after a one-shot camera read can outlive that
    # camera sample forever; retries must not wait on an acquisition that ended.
    bundle = acquire(service, address, cap, timeout, state_targets)
    samples = bundle if state_targets else (bundle,)
    sample = samples[0]
    with service.store.condition:
        if any(service.store.sample_state(value) != 'active' for value in samples):
            raise ObservationError('source_replaced')
        if any(time.monotonic()-value.received_mono > .5 for value in samples):
            raise ObservationError('stale_or_no_new_sample')
        if any(value.timestamp_ns <= 0 or time.time_ns()-value.timestamp_ns > 500_000_000 for value in samples):
            raise ObservationError('stale_source_timestamp')
        clocks = {value.clock_id for value in samples}
        by_source = len(clocks)==1 and '' not in clocks and 'platform.receipt' not in clocks
        stamps = [value.timestamp_ns/1e9 if by_source else value.received_mono for value in samples]
        if max(stamps)-min(stamps) > .1:
            raise ObservationError('alignment_unavailable')
        service.store._remember_consumed(samples[1:])
    description = service.describe(address)
    slots = {target.instance_id: slot for slot, target in camera_targets(description).items()}
    connection = getattr(service.device(address).state, 'c', None)
    for alias, actual in getattr(connection, 'aliases', {}).items():
        if alias in slots: slots[actual] = slots[alias]
    item = pb.Sample.FromString(sample.payload)
    images = MessageToDict(item.values).get('images', [])
    views, metadata = {}, {}
    for image in images:
        instance = image['target']['instance_id']
        slot = slots.get(instance)
        if slot is None: continue
        def decode(_, image=image):
            import numpy as np
            from PIL import Image
            data = base64.b64decode(image['data'], validate=True)
            with Image.open(io.BytesIO(data)) as pixels:
                with service._conversion(sample, pixels.width, pixels.height, copies=3):
                    value = np.asarray(pixels.convert('RGB')).copy()
                    value.setflags(write=False)
                    return value
        views[slot] = service.store.derive(sample, ('observation_rgb', instance), decode,
            wait_s=service.conversion_wait_s, cancel=lambda: service._conversion_cancelled(sample))
        metadata[slot] = dict(frame_id=sample.identity+':'+instance, instance=instance, capability='rgb',
            clock_id=image['clock_id'], timestamp_source=image['timestamp_source'],
            timestamp_unix_ms=int(image['timestamp_unix_ns'])//1_000_000,
            native_frame_id=image['frame_id'], capture_group_frame_id=sample.identity,
            capture_consumer='observation', width=int(views[slot].shape[1]), height=int(views[slot].shape[0]))
    if set(views) != set(slots.values()) or not views:
        raise ObservationError('incomplete_camera_collection')
    result = dict(rgb_arrays=views, metadata=metadata,
        alignment_quality='source_clock' if by_source else 'receipt_only',
        timestamp_unix_ms=min(m['timestamp_unix_ms'] for m in metadata.values()))
    if state_targets:
        frame = pb.DataFrame(sequence=1, emitted_at_unix_ns=time.time_ns())
        for source in samples[1:]:
            state = pb.Sample.FromString(source.payload);state.frame_id = source.identity
            frame.samples.append(state)
        result['state_frame'] = base64.b64encode(frame.SerializeToString()).decode('ascii')
    return result
