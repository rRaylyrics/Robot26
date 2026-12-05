"""RAP backends sharing one simulator owner process."""
import base64
import math
import time

from ...model import ActionFailed, capability_key, struct
from ...protocol import rap_pb2 as pb
from .profiles import ARMS, CAMERAS, capabilities
from .constants import TRACK_LOSS_STEPS, TRACK_POSITION_ERROR_M, TRACK_ROTATION_ERROR_RAD
from .constants import GRIPPERS, SIDES, SIDE_OF_ARM, action_mode, motion_arms
from ..common.device_forms import group_devices
from . import public


def _completion(target):
    action = target["action"]
    default = ("commands_sent" if action_mode(action) == "track"
               or target["capability"] == "set_gripper_position" else "target_reached")
    return action.get("completion", default)


class RoboDojoAdapter:
    def __init__(self, worker):
        self.worker = worker
        self._tracking_errors = {}
        self.env = self
        self.devices = [pb.Device(**device) for device in worker.info["devices"]]
        self.simulation_clock = bool((worker.info.get('simulation_clock') or {}).get('available'))
        budget = worker.info.get('episode_budget') or {}
        if self.simulation_clock or budget.get('live_target'):
            self.devices.append(pb.Device(instance_id='simulation', type='simulation', parent_id='robot'))
        group_devices(self.devices)
        self.streams = worker.info.get("rgb_streams", {})
        self.preview_images = any(v.get('transport') == 'whep' for v in self.streams.values())
        self.capabilities = capabilities(worker.info["control_dt_s"], worker.info["arm_joint_counts"],
                                         camera_calibration=worker.info['camera_calibration'],
                                         tcp_frames=worker.info['tcp_frames'],
                                         rgb_stream=bool(self.streams), simulation_clock=self.simulation_clock)
        if self.preview_images:
            for cap in self.capabilities:
                if cap.instance_id in CAMERAS and cap.capability == 'rgb':
                    cap.definition.profile = 'rap://robodojo/rgb-media/v1'
                    cap.definition.output.fields['contentMediaType'].string_value = 'image/jpeg'
                    cap.definition.semantics.update({'encoding':'jpeg', 'lossless':False,
                        'source':'shared native capture; compressed RGB Read or declared WHEP preview',
                        'lossless_collection':'cam.rgb returns aligned original PNGs'})
        if worker.info.get('body_reference'):
            for cap in self.capabilities:
                if cap.instance_id in ARMS and cap.capability == 'state':
                    cap.definition.profile += '/spatial/v1'
                    cap.definition.output.fields['properties'].struct_value.update({
                        'T_world_base': {'type': 'array'}, 'spatial_reference': {'type': 'object'}})
                    cap.definition.semantics.update({'model_body_frame': 'robot_base',
                        'body_reference': worker.info['body_reference']})
        for cap in self.capabilities:
            facts = worker.info.get('joint_home_motion', {}).get(cap.instance_id)
            if not facts:
                continue
            if cap.capability == 'state':
                cap.definition.profile += '/home-reference/v1'
                cap.definition.output.fields['properties'].struct_value.update({'home_reference': {'type': 'object'}})
            elif cap.capability == 'move_joints':
                cap.definition.semantics.update({'joint_home': {
                    **facts, 'reference_field': 'home_reference', 'position_field': 'joints_pos',
                    'unit': 'rad', 'reference_kind': 'episode_initial_measured', 'episode_input': 'expected_episode_id',
                    'collision_checking': False}})
        self.contracts = public.contracts(self.capabilities)
        from ..common.recording_read import RecordingRead
        recording = [c for c in self.capabilities if c.capability == 'recording_frame']
        self.io_providers = [RecordingRead(self, recording)] if recording else []
        if budget.get('live_target'):
            from ..common.episode_budget import EpisodeBudgetControl
            self.io_providers.append(EpisodeBudgetControl(self.worker, (1 << 53)-1))
        self.capabilities = [c for c in self.capabilities if c not in recording]

    def describe_structure(self, model):
        public.structure(self, model)

    @classmethod
    def launch(cls, **options):
        from .transport import WorkerProcess
        worker = WorkerProcess(**options)
        try:
            return cls(worker)
        except BaseException:
            worker.close()
            raise

    def validate(self, targets):
        # Runtime already validates identities, schemas and finite numbers.
        motion_arms(targets)
        options = {(_completion(t), action_mode(t["action"])) for t in targets}
        if len(options) != 1:
            raise ValueError("synchronized arms must use the same completion and mode")
        for target in targets:
            if target["capability"] == "move_eef" and math.hypot(*target["action"]["target_pose"][3:]) == 0:
                raise ValueError("nonzero quaternion required")

    def plan(self, targets, expected_episode_id):
        return self.worker.call("plan", targets=targets, expected_episode_id=expected_episode_id)

    def execute(self, targets, context):
        context.checkpoint()
        if context.sequence == 1:
            self._tracking_errors.clear()
            self.recording_error = (context.action_id, "")
            try:
                self.worker.call("start_action_recording", action_id=context.action_id)
            except Exception as exc:
                self.recording_error = (context.action_id, str(exc))
        try:
            plan = self.worker.call("prepare", targets=targets)
        except ValueError as exc:
            state = self.worker.call("env_state")
            raise ActionFailed(str(exc), dict(episode_id=state["episode_id"], executed_steps=0,
                feedback={}, completion="not_executed", failed_stage="prepare")) from exc
        count = plan["required_steps"]
        completion = _completion(targets[0])
        for _ in range(count):
            context.checkpoint()
            tick = self.worker.call("tick")
            if tick["done"]:
                break
            if tick.get("feedback"):
                self._check_tracking(tick["feedback"], targets, context)
                if completion == "target_reached" and tick["feedback"].get("target_reached"):
                    break
            if tick["action_complete"]:
                break
        context.checkpoint()
        result = tick.get("feedback") or self.worker.call("feedback")
        if not tick.get("feedback") and not tick["done"]:
            self._check_tracking(result, targets, context)
        result["completion"] = completion
        if tick["done"]:
            if result["episode_success"]:
                result["stream_end_reason"] = "episode_succeeded"
                context.completed = True
                return result
            raise ActionFailed("episode ended without success", result)
        if completion == "target_reached" and not result["target_reached"]:
            result["failed_stage"] = "completion"
            raise ActionFailed("target did not reach requested tolerance; inspect measured feedback before replanning", result)
        return result

    def _check_tracking(self, result, targets, context):
        # A completed command can still be far from its requested TCP. Only
        # model streams that requested this check are fenced on sustained lag.
        counts = {}
        for target in targets:
            ident, action = target['instance_id'], target['action']
            if not action.get('stop_on_tracking_loss') or action_mode(action) != 'track':
                continue
            detail = result['feedback'][ident]
            position, rotation = detail['position_error_m'], detail['orientation_error_rad']
            if position > TRACK_POSITION_ERROR_M or rotation > TRACK_ROTATION_ERROR_RAD:
                counts[ident] = self._tracking_errors.get(ident, 0) + 1
                if counts[ident] >= TRACK_LOSS_STEPS:
                    result.update(failed_stage='tracking_lost', failed_target=ident,
                                  applied_sequence=context.sequence)
                    raise ActionFailed(f'{ident} lost TCP tracking for {counts[ident]} steps '
                                       f'({position:.3f} m, {rotation:.3f} rad)', result)
        self._tracking_errors = counts

    def finish_action(self, context):
        try:
            recording = self.worker.call("stop_action_recording", action_id=context.action_id)
            action_id, error = getattr(self, "recording_error", (None, ""))
            if action_id == context.action_id and error:
                recording = {"status": "failed", "error": error, "files": []}
        except Exception as exc:
            # An artifact error must not turn executed motion into a retry.
            recording = {"status": "failed", "error": str(exc), "files": []}
        return {"recording": {**recording, "action_id": context.action_id, "storage": "rap_server"}}

    def set_paused(self, context, paused):
        # Runtime owns the pause event; execute() checkpoints between control steps.
        pass

    def stop(self, reason):
        self.worker.call("hold")

    def read(self, targets):
        samples = []
        ordinary = []
        for target in targets:
            if target.instance_id != 'simulation':
                ordinary.append(target)
                continue
            value = self.worker.call('world_clock_state')
            sample = pb.Sample(target=target, timestamp_unix_ns=int(value['timestamp_unix_ns']),
                clock_id='robodojo:unix', timestamp_source='simulated')
            value = {k: value[k] for k in ('episode_id', 'physics_step', 'physics_dt_s', 'decimation', 'simulation_time_s')}
            sample.values.CopyFrom(struct(value))
            samples.append(sample)
        targets = ordinary
        cameras = [t for t in targets if t.instance_id in CAMERAS]
        jpeg = self.preview_images and any(t.capability=='rgb' for t in cameras)
        options = dict(images=any(t.capability=='rgb' and (t.instance_id=='cam' or not self.preview_images) for t in targets),
                       geometry=any(t.capability=='camera_geometry' for t in cameras),
                       depth=any(t.capability=='depth' for t in cameras))
        if jpeg:
            options['jpeg'] = True
        snapshot = self.worker.call("snapshot", **options) if any(
                                        t.capability != "rgb_stream" for t in targets) else {}
        for target in targets:
            sample = pb.Sample(target=target, timestamp_unix_ns=snapshot.get("timestamp_unix_ns", time.time_ns()),
                clock_id="robodojo:unix", timestamp_source="simulated")
            if target.capability == "rgb_stream":
                value = ({'streams': [self.streams[c] for c in CAMERAS]}
                         if target.instance_id == 'cam' else self.streams[target.instance_id])
                sample.values.CopyFrom(struct(value))
                sample.timestamp_source = "host"
            elif target.instance_id == "cam":
                # The native snapshot already contains base64 PNGs. Keep a single
                # target Sample; nested image identities remain the physical sources.
                arm = snapshot["arms"][SIDES[0]]
                images = []
                for camera, native in CAMERAS.items():
                    data = snapshot["images"][camera]
                    if not data:
                        raise RuntimeError(f"missing RGB: {camera}")
                    images.append(dict(target=dict(instance_id=camera, capability="rgb"),
                        data=data, encoding="png", frame_id=native + "_optical",
                        timestamp_unix_ns=str(sample.timestamp_unix_ns),
                        clock_id=sample.clock_id, timestamp_source=sample.timestamp_source))
                sample.values.CopyFrom(struct(dict(images=images,
                    capture_id=arm["capture_id"], episode_id=arm["episode_id"], simulation_step=arm["simulation_step"])))
                sample.encoding = "application/json"
            elif target.instance_id in ARMS:
                sample.values.CopyFrom(struct(snapshot["arms"][SIDE_OF_ARM[target.instance_id]]))
                sample.frame_id = "environment_world"
            elif target.instance_id in GRIPPERS:
                arm = snapshot["arms"][SIDE_OF_ARM[GRIPPERS[target.instance_id]]]
                sample.values.CopyFrom(struct(dict(position=arm["gripper"],
                    commanded_position=arm["gripper_native"], physical=arm["gripper_physical"],
                    episode_id=arm["episode_id"], simulation_step=arm["simulation_step"])))
            elif target.capability == "camera_geometry":
                sample.values.CopyFrom(struct(snapshot["camera_geometry"][target.instance_id]))
                sample.frame_id = CAMERAS[target.instance_id] + "_optical"
            else:
                depth = target.capability == "depth"
                key = 'depth' if depth else 'jpeg_images' if self.preview_images else 'images'
                sample.data = base64.b64decode(snapshot[key][target.instance_id])
                sample.encoding = "npy" if depth else 'jpeg' if self.preview_images else "png"
                sample.frame_id = CAMERAS[target.instance_id] + "_optical"
            samples.append(sample)
        return samples

    def read_native(self, targets, *, recording_after=None):
        if len(targets) != 1 or targets[0].instance_id != 'simulation' or targets[0].capability != 'recording_frame':
            raise ValueError('recording frames require their one atomic target')
        value = self.worker.call('recording_frame', after=list(recording_after) if recording_after else None)
        if value is None:
            return None
        return [pb.Sample(target=targets[0], values=struct(value), encoding='application/json',
            timestamp_unix_ns=int(value['timestamp_unix_ns']), clock_id=value['clock_id'],
            timestamp_source='native_completed_render', frame_id=value['capture_id'])]

    @property
    def status_cache_only(self):
        return callable(getattr(self.worker, 'cached_health', None))

    def status(self):
        state = self.worker.cached_health() if self.status_cache_only else self.worker.call("env_state")
        available = ("available", "") if state["ready"] else ("unavailable", state.get("error", "not ready"))
        return {capability_key(c): (("unavailable", state["camera_error"])
                if (c.instance_id in CAMERAS or c.instance_id == "cam") and state.get("camera_error") else available)
                for c in self.capabilities}

    def describe_env(self):
        return self.worker.call("describe")

    def get_env_state(self, include_score=False):
        return self.worker.call("env_snapshot", include_score=include_score)

    def reset_env(self, *, seed=None, task="", expected_episode_id="", options=None):
        return self.worker.call("reset", seed=seed, task=task, expected_episode_id=expected_episode_id,
                                options={} if options is None else options)

    def start_recording(self):
        return self.worker.call("start_recording")

    def stop_recording(self):
        return self.worker.call("stop_recording")

    def close(self):
        self.worker.close()
