"""Legacy image envelopes from one platform-selected image/state snapshot."""
import base64
import time

import grpc


# State-side failures that do not prove the images are unusable. Only callers
# that explicitly opt into image-only degradation may use this list; a caller
# that requires paired evidence still fails on every one of these codes.
_IMAGE_ONLY_STATE_CODES = frozenset({
    'missing_source', 'source_unavailable', 'stale_or_no_new_sample',
    'alignment_unavailable', 'stale_source_timestamp', 'clock_unaligned',
    'timestamp_unknown', 'capability_unavailable', 'deadline_exceeded',
})


def paired_observation(address, transport, timeout, *, allow_image_only=False):
    from cerebellum_robot import motion_pb2, platform_observations
    from cerebellum_robot.rap_protocol import rap_pb2

    from .store import ObservationError
    from .service import RAP_QUOTA_CODE

    deadline = time.monotonic() + timeout
    # Keep a separate budget for fresh RGB when optional state stops arriving.
    pair_deadline = time.monotonic() + min(1., timeout / 2.) if allow_image_only else deadline
    state_error = None
    targets = None
    try:
        targets = transport.arm_targets(max(0., pair_deadline - time.monotonic()))
        selected = platform_observations.read_model_snapshot(
            address, timeout=max(0., pair_deadline - time.monotonic()),
            state_targets=transport._tx_targets(targets), quality=95)
    except (ObservationError, platform_observations.ObservationClientError) as exc:
        if not allow_image_only or exc.code not in _IMAGE_ONLY_STATE_CODES | {RAP_QUOTA_CODE}:
            raise
        state_error = exc.code
    except grpc.RpcError as exc:
        if not allow_image_only or exc.code() != grpc.StatusCode.DEADLINE_EXCEEDED:
            raise
        state_error = "deadline_exceeded"
    if state_error:
        # Read the same platform-owned camera sources with the normal freshness
        # checks. Control callers that require paired evidence never reach here.
        remaining = deadline - time.monotonic()
        if remaining <= 0.:
            raise ObservationError("capture_deadline")
        selected = platform_observations.read_model_snapshot(address, timeout=remaining, quality=95)
    frame = rap_pb2.DataFrame()
    state = None
    if state_error is None:
        frame.ParseFromString(base64.b64decode(selected['state_frame']))
        state = transport._robot_state(frame, targets)
    obs = motion_pb2.RobotObservation(timestamp_unix_ms=selected['timestamp_unix_ms'])
    for name, encoded in selected['jpeg_views'].items():
        meta = selected['metadata'][name]
        getattr(obs, name).CopyFrom(motion_pb2.EncodedImage(
            data=base64.b64decode(encoded), format='jpeg', frame_id=meta['frame_id'],
            timestamp_unix_ms=meta['timestamp_unix_ms'],
            timestamp_source=meta['timestamp_source']))
    provenance = {
        'capture_source': selected['capture_source'],
        'alignment_quality': 'unavailable' if state_error else selected['alignment_quality'],
        'camera_samples': {name: dict(meta) for name, meta in selected['metadata'].items()},
        'state_samples': [dict(frame_id=s.frame_id, clock_id=s.clock_id,
            instance=s.target.instance_id, capability=s.target.capability,
            timestamp_unix_ns=s.timestamp_unix_ns, timestamp_source=s.timestamp_source)
            for s in frame.samples],
    }
    if state_error:
        provenance.update(state_error=state_error, observation_mode='image_only',
                          image_alignment_quality=selected['alignment_quality'])
    return obs, state, provenance
