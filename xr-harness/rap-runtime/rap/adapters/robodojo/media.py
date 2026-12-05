"""CPU-only state and recorder processes. Neither imports or calls Isaac."""
import argparse
import base64
import io
import json
from pathlib import Path
import select
import socket
import traceback

from .frames import Frames, SLOTS
from .transport import receive, send
from .constants import ARMS, SIDE_OF_ARM, CAMERAS


def encode_recording_frame(raw):
    """One real completed capture; native time never comes from WHEP receipt."""
    state = raw['env']
    clock = dict(episode_id=state['episode_id'], physics_step=state['physics_steps'],
        physics_dt_s=state['physics_dt_s'], decimation=state['decimation'],
        simulation_time_s=state['simulation_time_s'])
    encoded = encode_snapshot(raw, jpeg=True, geometry=True)
    capture_ids = {arm['capture_id'] for arm in raw['arms'].values()}
    if len(capture_ids) != 1:
        raise RuntimeError('native recording capture identities differ')
    capture_id = capture_ids.pop()
    for arm in raw['arms'].values():
        if arm['episode_id'] != clock['episode_id'] or arm['simulation_step'] != clock['physics_step']:
            raise RuntimeError('native recording state and physics clock differ')
    for geometry in raw['camera_geometry'].values():
        if (geometry['episode_id'] != clock['episode_id'] or geometry['simulation_step'] != clock['physics_step']
                or geometry['capture_id'] != capture_id):
            raise RuntimeError('native recording camera and physics clock differ')
    return dict(clock=clock, capture_id=capture_id, timestamp_unix_ns=str(raw['timestamp_unix_ns']),
        clock_id='robodojo:unix',
        images=[dict(target=dict(instance_id=camera, capability='rgb'), data=encoded['jpeg_images'][camera],
            encoding='jpeg', timestamp_unix_ns=str(raw['timestamp_unix_ns']),
            frame_id=capture_id+':'+camera, coordinate_frame_id=raw['camera_geometry'][camera]['optical_frame_id'],
            geometry=dict(raw['camera_geometry'][camera], available=True), simulation_clock=clock) for camera in CAMERAS],
        states=[dict(target=dict(instance_id=arm, capability='state'), values=raw['arms'][SIDE_OF_ARM[arm]]) for arm in ARMS])


def encode_snapshot(raw, *, images=False, geometry=False, depth=False, jpeg=False):
    result = {key: raw[key] for key in ("arms", "timestamp_unix_ns")}
    if images or depth or geometry or jpeg:
        if raw.get("camera_error"):
            raise RuntimeError(raw["camera_error"])
    if geometry:
        result["camera_geometry"] = raw["camera_geometry"]
    if images:
        import cv2
        result["images"] = {}
        for name, rgb in raw["rgb"].items():
            ok, png = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR),
                                   [cv2.IMWRITE_PNG_COMPRESSION, 1])
            if not ok:
                raise RuntimeError("PNG encoding failed")
            result["images"][name] = base64.b64encode(png).decode()
    if depth:
        import numpy as np
        result["depth"] = {}
        for name, pixels in raw["depth"].items():
            buffer = io.BytesIO()
            np.save(buffer, pixels.astype("<f4", copy=False), allow_pickle=False)
            result["depth"][name] = base64.b64encode(buffer.getvalue()).decode()
    if jpeg:
        import cv2
        result['jpeg_images'] = {}
        for name,rgb in raw['rgb'].items():
            ok,encoded = cv2.imencode('.jpg', cv2.cvtColor(rgb,cv2.COLOR_RGB2BGR),[cv2.IMWRITE_JPEG_QUALITY,90])
            if not ok:
                raise RuntimeError('JPEG encoding failed')
            result['jpeg_images'][name] = base64.b64encode(encoded).decode()
    return result


class StateReader:
    def __init__(self, frames, status_path=None):
        self.frames, self.status_path = frames, status_path
        self.sequence, self.raw, self.cache = 0, None, {}
        self.recording_key = self.recording_frame = None

    def call(self, method, **params):
        if method == 'recording_frame' and params.get('after') is not None:
            # A suspended/idle world has no new exposure. Check its committed
            # counter without copying pixel arrays or repeating JPEG payloads.
            health = self.frames.health()
            if not health.get('ready') or health.get('camera_error'):
                raise RuntimeError(health.get('error') or health.get('camera_error') or 'environment is resetting')
            if params['after'] == [health['episode_id'], health['physics_steps']]:
                return None
        if self.raw is None or self.frames.latest() != self.sequence:
            try:
                sequence, raw = self.frames.read()
            except LookupError:
                sequence, raw = self.frames.read()
            self.sequence, self.raw, self.cache = sequence, raw, {}
        raw = self.raw
        if method in ("env_state", "env_snapshot"):
            result = dict(raw["env"])
            if params.get("include_score") and not result["ready"]:
                raise RuntimeError(result.get("error") or "environment is resetting")
            result["camera_error"] = raw.get("camera_error", "")
            result["recording"] = json.loads(self.status_path.read_text()) if self.status_path else {"status": "idle"}
            if not params.get("include_score"):
                result.pop("score", None)
            return result
        if not raw["env"]["ready"]:
            raise RuntimeError(raw["env"].get("error") or "environment is resetting")
        if method == 'recording_frame':
            if raw.get('camera_error'):
                raise RuntimeError(raw['camera_error'])
            key = (raw['env']['episode_id'], raw['env']['physics_steps'])
            if self.recording_key != key:
                self.recording_frame = encode_recording_frame(raw)
                self.recording_key = key
            return self.recording_frame
        key = tuple(sorted(params.items()))
        if key not in self.cache:
            self.cache[key] = encode_snapshot(raw, **params)
        return self.cache[key]


class Recorder:
    def __init__(self, frames, output):
        self.frames, self.output = frames, output
        self.sequence = frames.latest()
        self.recordings = {}
        self.action_id = ""
        self.previous_frame = None
        self.status_path = Path(output).parent / "recording-status.json"
        self.last_status = None
        self.publish_status()

    def publish_status(self):
        recording = self.recordings.get("manual")
        status = recording.info() if recording else {"status": "idle"}
        if status != self.last_status:
            temporary = self.status_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(status))
            temporary.replace(self.status_path)
            self.last_status = status

    def drain(self, end=None):
        end = self.frames.latest() if end is None else end
        if not any(r.active for r in self.recordings.values()):
            self.sequence = end
            return
        for sequence in range(max(self.sequence + 1, end - SLOTS + 1), end + 1):
            try:
                if sequence != self.sequence + 1:
                    raise LookupError("recorder fell behind shared capture ring")
                _, raw = self.frames.read(sequence)
                if not raw.get("recordable"):
                    continue
                for recording in self.recordings.values():
                    if recording.active:
                        if raw["env"]["episode_id"] != recording.episode_id:
                            raise RuntimeError("recording episode changed")
                        if raw.get("camera_error"):
                            raise RuntimeError(raw["camera_error"])
                        recording.append(raw["rgb"])
                        if recording.trace:
                            recording.write_state(raw, next(iter(recording.counts.values())) - 1)
            except Exception as exc:
                # Report an incomplete clip, never block/retry executed motion.
                for recording in self.recordings.values():
                    if recording.active:
                        recording.fail(exc)
            finally:
                self.sequence = sequence

    def call(self, method, **params):
        from .recording import Recording
        self.drain()
        action = "action" in method
        name = "action" if action else "manual"
        recording = self.recordings.get(name)
        if method == "recording_info":
            return recording.info() if recording else {"status": "idle"}
        if method.startswith("start"):
            if not action and recording and not recording.finished:
                return recording.info()
            if recording:
                recording.stop()
            _, raw = self.frames.read()
            if not raw["env"]["ready"]:
                raise RuntimeError("environment is not ready")
            self.action_id = params.get("action_id", self.action_id)
            recording = Recording(self.output, raw["env"]["episode_id"], raw["fps"], keyframes=action)
            if action:
                start = params.get("step", raw["env"]["steps"])
                parent = raw["env"].get("restored_from")
                if self.previous_frame and self.previous_frame[:2] == (recording.episode_id, start):
                    parent = self.previous_frame[2]
                recording.start_trace(self.action_id, raw, start, parent)
            self.recordings[name] = recording
            return recording.info()
        if action and params.get("action_id", self.action_id) != self.action_id:
            return {"status": "empty", "files": []}
        if not recording:
            return {"status": "idle", "files": []}
        result = recording.stop(params.get("step"))
        trace = result.get("state_trace", {})
        if trace.get("status") == "saved" and trace["frames"]:
            self.previous_frame = (recording.episode_id, trace["end_step"],
                dict(recording_id=result["recording_id"], frame_index=trace["frames"] - 1))
        return result

    def close(self):
        self.drain()
        for recording in self.recordings.values():
            recording.stop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fd", type=int, required=True)
    parser.add_argument("--frames-fd", type=int, required=True)
    parser.add_argument("--role", choices=("state", "record"), required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    # One cache-reader owner already serializes these operations. Avoid hundreds
    # of OpenCV threads competing with Isaac and the three video encoders.
    import cv2
    cv2.setNumThreads(1)
    sock, frames = socket.socket(fileno=args.fd), Frames(args.frames_fd)
    handler = (StateReader(frames, Path(args.output) / "recording-status.json") if args.role == "state"
               else Recorder(frames, Path(args.output) / "recordings"))
    send(sock, {"ok": True, "result": {}})
    try:
        while True:
            if args.role == "record":
                handler.drain()
                handler.publish_status()
            if not select.select([sock], [], [], .005 if args.role == "record" else None)[0]:
                continue
            request = receive(sock)
            if request["method"] == "close":
                if args.role == "record":
                    handler.close()
                    handler.publish_status()
                send(sock, {"ok": True, "result": {}})
                break
            try:
                result = handler.call(request["method"], **request["params"])
                if args.role == "record":
                    handler.publish_status()
                send(sock, {"ok": True, "result": result})
            except Exception as exc:
                traceback.print_exc()
                send(sock, {"ok": False, "type": type(exc).__name__, "error": str(exc)})
    except (EOFError, BrokenPipeError):
        pass
    finally:
        if args.role == "record":
            handler.close()
        frames.close()
        sock.close()


if __name__ == "__main__":
    main()
