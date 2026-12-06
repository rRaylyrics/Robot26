"""Standard rosbag2 export for infra/rosbag-parse (cloud replay parse contract).

Why this layer exists (see NATIVE_RECORDING.md / docs/reference/RUN_API.md section 7):

* The cloud infra/rosbag-parse data_parse_ros2.py only accepts a standard ROS2
  bag (a .tar that extracts to a rosbag2 directory: metadata.yaml + .db3/.mcap);
  there is no native_episode.json adapter in that repository.
* The platform-owned ReplayStore capture is fully isomorphic to that contract --
  identical camera topic names, dual-arm /left_arm/state/end_pose +
  /right_arm/state/end_pose (CX002 naming), and identical timestamp precedence
  (header.stamp first, bag receive time fallback).
* At harvest we therefore write a second, standards-compliant copy of the same
  samples: original data in parser format (CompressedImage / PoseStamped /
  JointState / WrenchStamped / Float64 / instruction String), plus the platform
  logs (vla.log, watcher.log, robot_rpc.jsonl, takeover/asr/mail jsonl, ...)
  under /cerebellum/logs/* custom topics. The current parser ignores unknown
  topics (they only show up in rosbag_stats, parsing is unaffected); a future
  parser upgrade can consume them without retrofitting historical bags.

Topic contract (verified end-to-end against rosbag-parse git_tag v260908.01):

  bag topic                                        message type                    source
  /camera_head_front/color/image_raw/compressed    sensor_msgs/CompressedImage     frames/*/camera_front.jpg (face master camera, required)
  /camera1/usb_cam1/image_raw/image_compressed     sensor_msgs/CompressedImage     frames/*/camera_left.jpg (required)
  /camera3/usb_cam3/image_raw/image_compressed     sensor_msgs/CompressedImage     frames/*/camera_right.jpg (required)
  /left_arm/state/end_pose, /right_arm/state/end_pose   geometry_msgs/PoseStamped  state.<side>.end_pose [x,y,z,qx,qy,qz,qw]
  /left_arm/state/joint, /right_arm/state/joint    sensor_msgs/JointState          state.<side>.joints_pos / joints_vel (effort not captured, empty)
  /gripper/state/left, /gripper/state/right        std_msgs/Float64                state.<side>.gripper
  /left_arm/wrench_ext_local, /right_arm/wrench_ext_local  geometry_msgs/WrenchStamped  state.<side>.wrench_local [Fx,Fy,Fz,Tx,Ty,Tz]
  /instruction_data                                std_msgs/String                 task instruction (once at bag start)
  /cerebellum/logs/*                               std_msgs/String                 platform logs: .jsonl one message per line, others one per file (chunked >1MiB)

Camera timestamps come from sample.json images[cam].timestamp_unix_ms
(header.stamp); missing values fall back to the sample observation time -- the
same precedence the parser applies when reading (nonzero header stamp first,
otherwise bag receive time). The bag carries one compressed image per frame.
Lossless source pixels stay in the recording archive, with their provenance
recorded in /cerebellum/source/metadata. Packages whose JPEGs were already deduplicated
after video encoding fall back to decoding <cam>.mp4 frame by frame (cv2 is
only imported on that fallback path).

Output: <package_dir>/<bag_name>.tar whose inner directory <bag_name>/ is a
rosbag2 sqlite3 bag (uncompressed db3); bag_name defaults to cerebellum_<task_id>.
When rosbags is not importable the export degrades to {"ok": False, "error": ...}
so harvest never fails because of this step.
"""
from __future__ import annotations

import file_lock
import json
import hashlib
import os
import shutil
import stat
import tarfile
import time
from contextlib import contextmanager

BAG_SCHEMA = "xr-standard-bag"
BAG_SCHEMA_VERSION = 2
PARSER_VERIFIED_TAG = "v260908.01"  # rosbag-parse git_tag verified compatible


@contextmanager
def export_slot(package_dir, *, blocking=True):
    """Share one export slot per package between finalization and repair."""
    fd = os.open(package_dir, os.O_RDONLY)
    try:
        operation = file_lock.LOCK_EX if blocking else file_lock.LOCK_EX | file_lock.LOCK_NB
        try:
            file_lock.flock(fd, operation)
        except BlockingIOError:
            if blocking:
                raise
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def archive_duty_cycle():
    """Fraction of time a background archive spends working."""
    try:
        value = float(os.environ.get("CEREBELLUM_FINALIZE_ARCHIVE_DUTY_CYCLE", "0.5"))
    except ValueError:
        return 0.5
    return value if 0.1 <= value <= 1.0 else 0.5


class ArchivePacer:
    """Pause between batches while keeping the same output open."""

    def __init__(self):
        self._rest_ratio = 1.0 / archive_duty_cycle() - 1.0
        self._started = time.monotonic()

    def __call__(self):
        if not self._rest_ratio:
            return
        elapsed = time.monotonic() - self._started
        if elapsed >= 0.05:
            time.sleep(min(elapsed, 0.1) * self._rest_ratio)
            self._started = time.monotonic()


class _PacedTarOutput:
    def __init__(self, handle, pace):
        self._handle = handle
        self._pace = pace

    def write(self, data):
        written = self._handle.write(data)
        self._pace()
        return written

# camera slot -> (bag topic, in-package JPEG name, mp4 name). The topics map 1:1
# onto the face/left/right entries of the rosbag-parse CAMERA_REGISTRY (face is
# the master camera; all three are required).
CAMERA_SPECS = (
    ("front", "/camera_head_front/color/image_raw/compressed", "camera_front.jpg", "front.mp4"),
    ("left", "/camera1/usb_cam1/image_raw/image_compressed", "camera_left.jpg", "left.mp4"),
    ("right", "/camera3/usb_cam3/image_raw/image_compressed", "camera_right.jpg", "right.mp4"),
)

_END_POSE_TOPICS = {"left": "/left_arm/state/end_pose", "right": "/right_arm/state/end_pose"}
_JOINT_TOPICS = {"left": "/left_arm/state/joint", "right": "/right_arm/state/joint"}
_GRIPPER_TOPICS = {"left": "/gripper/state/left", "right": "/gripper/state/right"}
_WRENCH_TOPICS = {"left": "/left_arm/wrench_ext_local", "right": "/right_arm/wrench_ext_local"}
_INSTRUCTION_TOPIC = "/instruction_data"

# Platform logs travel with the bag: file name -> topic. *.jsonl is streamed one
# message per line (timestamp from the line's timestamp_unix_ms / ts_unix_ms,
# falling back to a +1ms sequence); every other file is a single message.
_LOG_FILE_TOPICS = (
    ("vla.log", "/cerebellum/logs/vla_log"),
    ("watcher.log", "/cerebellum/logs/watcher_log"),
    ("vla_exit.json", "/cerebellum/logs/vla_exit"),
    ("trajectory.jsonl", "/cerebellum/logs/trajectory"),
    ("takeover.jsonl", "/cerebellum/logs/takeover"),
    ("takeover_trajectory.jsonl", "/cerebellum/logs/takeover_trajectory"),
    ("asr_markers.jsonl", "/cerebellum/logs/asr_markers"),
    ("asr_used.jsonl", "/cerebellum/logs/asr_used"),
    ("robot_rpc.jsonl", "/cerebellum/logs/robot_rpc"),
    ("monitor_inbox.jsonl", "/cerebellum/logs/monitor_inbox"),
    ("mail.jsonl", "/cerebellum/logs/mail"),
    ("state.json", "/cerebellum/logs/state"),
)
_TRAINING_LOG_FILE_TOPICS = tuple(
    (name + ".jsonl", "/cerebellum/logs/" + name.replace("-", "_"))
    for name in ("runtime-events", "system-events", "plan_updates",
                 "measured_trajectory", "recording_clock")
)
_LOG_TS_KEYS = ("timestamp_unix_ms", "ts_unix_ms")
_LOG_CHUNK_BYTES = 1_000_000  # per-message body cap; larger files are split in order

_STRING_MSGTYPE = "std_msgs/msg/String"


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _ms_to_stamp_pair(ms):
    ns = _ms_to_ns(ms)
    return ns // 1_000_000_000, ns % 1_000_000_000


def _ms_to_ns(ms):
    return max(0, ms * 1_000_000 if isinstance(ms, int) else round(ms * 1_000_000))


def _load_rosbags():
    """Import rosbags lazily; None when not installed (export degrades to error)."""
    try:
        from rosbags.rosbag2 import Writer
        from rosbags.typesys import Stores, get_typestore
        return Writer, Stores, get_typestore
    except ImportError:
        return None


def _read_sample(sample_dir):
    try:
        with open(os.path.join(sample_dir, "sample.json"), "rb") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _collect_camera_frame(sample_dir, fallback_ts_ms, document, cam, jpeg_name):
    """Index a preview JPEG. The writer loads its bytes when serializing it."""
    meta = (document.get("images") or {}).get("camera_" + cam) or {}
    path = os.path.join(sample_dir, jpeg_name)
    try:
        info = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        return None
    ts_ms = _int_or_none(meta.get("timestamp_unix_ms"))
    if ts_ms is None:
        ts_ms = fallback_ts_ms
    return path, ts_ms

def _decode_mp4_frames(mp4_path, t0_ms, fps):
    """JPEG fallback: decode mp4 frames at the constructive timestamp mapping
    (frame i == t0 + i/fps, the same identity the video encoder used)."""
    import cv2  # noqa: PLC0415 - only needed on the fallback path
    from recording_archive import ARCHIVE_JPEG_QUALITY
    frames = []
    cap = cv2.VideoCapture(mp4_path)
    try:
        index = 0
        while True:
            ok, image = cap.read()
            if not ok:
                break
            encoded_ok, encoded = cv2.imencode(
                ".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, ARCHIVE_JPEG_QUALITY])
            if encoded_ok:
                frames.append(
                    (encoded.tobytes(), int(round(t0_ms + index * 1000.0 / fps))))
            index += 1
    finally:
        cap.release()
    return frames


def _collect_messages(package_dir, samples, episode, *, pace=None, include_source=False):
    """Gather every stream message as (topic, stamp_ms, payload_dict).

    Returns (messages, per-topic-counts). Timestamps are milliseconds; the
    writer converts them to nanoseconds and header.stamp.
    """
    messages = []
    stats = {}
    ordered = sorted(
        (s for s in samples if isinstance(s, dict)),
        key=lambda item: _int_or_none(item.get("timestamp_unix_ms")) or 0)
    native_mode = any(row.get('simulation_clock') for row in ordered)
    for sample in ordered:
        if pace is not None:
            pace()
        if sample.get('simulation_segment_excluded'):
            continue
        sample_ts = _int_or_none(sample.get("timestamp_unix_ms"))
        sample_dir = os.path.join(package_dir, str(sample.get("path") or ""))
        document = _read_sample(sample_dir)
        if not isinstance(document, dict):
            if include_source:
                raise ValueError("training sample metadata missing: " + sample_dir)
            continue
        native_ms = sample.get('simulation_elapsed_ms') if native_mode else None
        if native_mode and native_ms is None:
            raise ValueError('native bag requires annotated exposure samples')
        images = document.get('images') or {}
        has_source = any((info or {}).get('source_file') for info in images.values())
        document_json = json.dumps(document, ensure_ascii=False) if native_mode or has_source or include_source else None
        if native_mode:
            topic = '/cerebellum/native_exposure'
            messages.append((topic, native_ms, {'kind': 'string',
                'data': document_json}))
            stats[topic] = stats.get(topic, 0)+1
        fallback_ts = _int_or_none(document.get("observation_timestamp_unix_ms"))
        if fallback_ts is None:
            fallback_ts = sample_ts
        for cam, topic, jpeg_name, _mp4 in CAMERA_SPECS:
            image_meta = images.get('camera_' + cam) or {}
            if image_meta.get('preview_deferred'):
                raise ValueError('source image preview preparation is incomplete')
            frame = _collect_camera_frame(
                sample_dir, fallback_ts, document, cam, jpeg_name)
            if frame is None or frame[1] is None:
                continue
            jpeg_path, ts_ms = frame
            if native_mode:
                ts_ms = native_ms
            # Header.frame_id is an optical coordinate frame, not sample identity.
            # The original unique frame ID and clock remain in source metadata.
            optical_frame = str(image_meta.get('optical_frame_id') or '')
            messages.append((topic, ts_ms, {
                "kind": "image_file", "path": jpeg_path, "frame_id": optical_frame}))
            stats[topic] = stats.get(topic, 0) + 1
            if include_source and image_meta.get("source_file"):
                filename = image_meta["source_file"]
                if filename != os.path.basename(filename):
                    raise ValueError("invalid training source filename")
                source_topic = f"/cerebellum/source/camera_{cam}/encoded"
                messages.append((source_topic, ts_ms, {
                    "kind": "image_file", "path": os.path.join(sample_dir, filename),
                    "frame_id": optical_frame, "format": image_meta["source_format"],
                    "sha256": image_meta.get("source_file_sha256"),
                    "timestamp_ns": (image_meta.get("source_timestamp_unix_ns")
                                     if not native_mode else None),
                }))
                stats[source_topic] = stats.get(source_topic, 0) + 1
        if has_source or include_source:
            source_topic = '/cerebellum/source/metadata'
            messages.append((source_topic, native_ms if native_mode else fallback_ts,
                {'kind': 'string', 'data': document_json}))
            stats[source_topic] = stats.get(source_topic, 0) + 1

        state = document.get("state") or {}
        state_ts = _int_or_none(state.get("timestamp_unix_ms"))
        if native_mode:
            state_ts = native_ms
        elif state_ts is None:
            state_ts = fallback_ts
        if state_ts is None:
            continue
        for side in ("left", "right"):
            arm = state.get(side) or {}
            end_pose = arm.get("end_pose")
            if isinstance(end_pose, list) and len(end_pose) == 7:
                messages.append((_END_POSE_TOPICS[side], state_ts, {
                    "kind": "pose", "position": end_pose[0:3],
                    "orientation": end_pose[3:7]}))
                stats[_END_POSE_TOPICS[side]] = stats.get(_END_POSE_TOPICS[side], 0) + 1
            joints_pos = arm.get("joints_pos")
            if isinstance(joints_pos, list) and joints_pos:
                joints_vel = arm.get("joints_vel")
                # effort = 关节电流（ReplayStore joints_cur，F-Gap1 补采前旧包为
                # 空，parser 的 follow_*_joint_cur 随之留空——合规，不伪造）。
                joints_cur = arm.get("joints_cur")
                messages.append((_JOINT_TOPICS[side], state_ts, {
                    "kind": "joint", "position": joints_pos,
                    "velocity": joints_vel if isinstance(joints_vel, list) else [],
                    "effort": joints_cur if isinstance(joints_cur, list) else []}))
                stats[_JOINT_TOPICS[side]] = stats.get(_JOINT_TOPICS[side], 0) + 1
            gripper = arm.get("gripper")
            if gripper is not None:
                try:
                    messages.append((_GRIPPER_TOPICS[side], state_ts, {
                        "kind": "float", "data": float(gripper)}))
                    stats[_GRIPPER_TOPICS[side]] = stats.get(_GRIPPER_TOPICS[side], 0) + 1
                except (TypeError, ValueError):
                    pass
            wrench = arm.get("wrench_local")
            if isinstance(wrench, list) and len(wrench) == 6:
                messages.append((_WRENCH_TOPICS[side], state_ts, {
                    "kind": "wrench", "force": wrench[0:3], "torque": wrench[3:6]}))
                stats[_WRENCH_TOPICS[side]] = stats.get(_WRENCH_TOPICS[side], 0) + 1

    # JPEG already deduplicated after video encoding: rebuild the stream from
    # the mp4 (deterministic slot-to-timestamp identity). Only for cameras that
    # collected no JPEG frames at all -- never double-write a mixed camera.
    cameras_meta = (episode or {}).get("cameras") or {}
    for cam, topic, _jpeg, mp4_name in CAMERA_SPECS:
        if native_mode or include_source or stats.get(topic):
            continue
        meta = cameras_meta.get(cam) or {}
        t0_ms = _int_or_none(meta.get("t0_unix_ms"))
        fps = meta.get("fps")
        mp4_path = os.path.join(package_dir, mp4_name)
        if t0_ms is None or not fps or not os.path.isfile(mp4_path):
            continue
        try:
            frames = _decode_mp4_frames(mp4_path, t0_ms, float(fps))
        except Exception:  # noqa: BLE001 - missing cv2 / decode failure is non-fatal
            frames = []
        for payload, ts_ms in frames:
            messages.append((topic, ts_ms, {
                "kind": "image", "data": payload, "frame_id": ""}))
            stats[topic] = stats.get(topic, 0) + 1
    return messages, stats



def _iter_log_messages(package_dir, base_ts_ms, *, include_source=False):
    """Platform logs -> (topic, stamp_ms, text) in the /cerebellum/logs namespace."""
    cursor = base_ts_ms
    log_files = _LOG_FILE_TOPICS + (_TRAINING_LOG_FILE_TOPICS if include_source else ())
    for file_name, topic in log_files:
        path = os.path.join(package_dir, file_name)
        if not os.path.isfile(path):
            continue
        if file_name.endswith(".jsonl"):
            try:
                handle = open(path, "r", encoding="utf-8", errors="replace")
            except OSError:
                continue
            with handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    ts_ms = None
                    try:
                        row = json.loads(line)
                    except ValueError:
                        row = None
                    if isinstance(row, dict):
                        for key in _LOG_TS_KEYS:
                            ts_ms = _int_or_none(row.get(key))
                            if ts_ms is not None:
                                break
                    if ts_ms is None:
                        cursor += 1
                        ts_ms = cursor
                    else:
                        cursor = max(cursor, ts_ms)
                    yield topic, ts_ms, line
        else:
            try:
                with open(path, "rb") as handle:
                    text = handle.read().decode("utf-8", errors="replace")
            except OSError:
                continue
            if not text:
                cursor += 1
                yield topic, cursor, ""
                continue
            # Per-message body cap: oversized files are split into an ordered
            # (+1ms) sequence so readers see chunks in their original order.
            for offset in range(0, len(text), _LOG_CHUNK_BYTES):
                cursor += 1
                yield topic, cursor, text[offset:offset + _LOG_CHUNK_BYTES]


def _write_bag(bag_dir, messages, instruction, instruction_ts_ms, typestore, Writer, *, pace=None):
    """Serialize messages into a rosbag2 sqlite3 directory (rosbags.Writer)."""
    np = __import__("numpy")
    types = typestore.types
    Header = types["std_msgs/msg/Header"]
    Time = types["builtin_interfaces/msg/Time"]
    CompressedImage = types["sensor_msgs/msg/CompressedImage"]
    JointState = types["sensor_msgs/msg/JointState"]
    PoseStamped = types["geometry_msgs/msg/PoseStamped"]
    Pose = types["geometry_msgs/msg/Pose"]
    Point = types["geometry_msgs/msg/Point"]
    Quaternion = types["geometry_msgs/msg/Quaternion"]
    WrenchStamped = types["geometry_msgs/msg/WrenchStamped"]
    Wrench = types["geometry_msgs/msg/Wrench"]
    Vector3 = types["geometry_msgs/msg/Vector3"]
    StringMsg = types[_STRING_MSGTYPE]
    Float64 = types["std_msgs/msg/Float64"]

    def stamp(ms):
        sec, nanosec = _ms_to_stamp_pair(ms)
        return Time(sec=int(sec), nanosec=int(nanosec))

    def serialize(payload_ts, payload):
        kind = payload.get("kind")
        if kind in ('image', 'image_file'):
            source_ns = payload.get('timestamp_ns')
            image_stamp = (Time(sec=source_ns // 1_000_000_000, nanosec=source_ns % 1_000_000_000)
                           if isinstance(source_ns, int) and source_ns > 0 else stamp(payload_ts))
            if kind == 'image_file':
                with open(payload['path'], 'rb') as handle:
                    pixels = handle.read()
                if not pixels:
                    raise ValueError("camera image is empty")
                checksum = payload.get("sha256")
                if checksum and hashlib.sha256(pixels).hexdigest() != checksum:
                    raise ValueError("training source checksum mismatch: " + payload["path"])
            else:
                pixels = payload['data']
            msg = CompressedImage(
                header=Header(stamp=image_stamp,
                              frame_id=payload["frame_id"]),
                format=payload.get('format', 'jpeg'),
                data=np.frombuffer(pixels, dtype=np.uint8))
            return "sensor_msgs/msg/CompressedImage", msg
        if kind == "pose":
            px, py, pz = (float(v) for v in payload["position"])
            qx, qy, qz, qw = (float(v) for v in payload["orientation"])
            msg = PoseStamped(
                header=Header(stamp=stamp(payload_ts), frame_id=""),
                pose=Pose(
                    position=Point(x=px, y=py, z=pz),
                    orientation=Quaternion(x=qx, y=qy, z=qz, w=qw)))
            return "geometry_msgs/msg/PoseStamped", msg
        if kind == "joint":
            msg = JointState(
                header=Header(stamp=stamp(payload_ts), frame_id=""), name=[],
                position=np.asarray(payload["position"], dtype=np.float64),
                velocity=np.asarray(payload["velocity"], dtype=np.float64),
                effort=np.asarray(payload["effort"], dtype=np.float64))
            return "sensor_msgs/msg/JointState", msg
        if kind == "wrench":
            fx, fy, fz = (float(v) for v in payload["force"])
            tx, ty, tz = (float(v) for v in payload["torque"])
            msg = WrenchStamped(
                header=Header(stamp=stamp(payload_ts), frame_id=""),
                wrench=Wrench(
                    force=Vector3(x=fx, y=fy, z=fz),
                    torque=Vector3(x=tx, y=ty, z=tz)))
            return "geometry_msgs/msg/WrenchStamped", msg
        if kind == "float":
            return "std_msgs/msg/Float64", Float64(data=float(payload["data"]))
        if kind == "string":
            return _STRING_MSGTYPE, StringMsg(data=str(payload["data"]))
        raise ValueError("unknown payload kind: " + str(kind))

    connections = {}
    ordered = sorted(messages, key=lambda item: (item[1], item[0]))
    instruction_written = False
    with Writer(bag_dir, version=9) as writer:
        if instruction:
            conn = writer.add_connection(
                _INSTRUCTION_TOPIC, _STRING_MSGTYPE, typestore=typestore)
            writer.write(conn, _ms_to_ns(instruction_ts_ms),
                         typestore.serialize_cdr(
                             StringMsg(data=instruction), _STRING_MSGTYPE))
            instruction_written = True
        for topic, payload_ts, payload in ordered:
            if pace is not None:
                pace()
            msgtype, msg = serialize(payload_ts, payload)
            if topic not in connections:
                connections[topic] = writer.add_connection(
                    topic, msgtype, typestore=typestore)
            writer.write(connections[topic], payload.get('timestamp_ns') or _ms_to_ns(payload_ts),
                         typestore.serialize_cdr(msg, msgtype))
    return instruction_written


def build_standard_bag(package_dir, task_id, instruction="", started_ms=None,
                       samples=None, episode=None, bag_name=None, keep_dir=False,
                       metadata=None, ended_ms=None, *, replacing_raw_bag=False, include_source=False):
    """Build <bag_name>.tar (rosbag2) inside package_dir.

    "samples" is the same [{timestamp_unix_ms, path}] list the video encoder
    and native episode index consume; "episode" is the native_episode.json
    dict (its cameras metadata drives the mp4 fallback; may be None).
    "metadata" carries optional business tags (task/detail/run_mode/
    vla_backend/card_id/operator_id/grounding_id) for /diversity_data;
    "ended_ms" bounds take_over segmentation (falls back to the latest
    message timestamp). The return value is a manifest-ready accounting
    dict; any failure degrades to {"ok": False, "error": ...} -- harvest
    must never sink with the export. Runs with closed takeover sessions get
    the @TAKE_OVER_MODE@ naming marker and a /take_over_data stream so the
    parser selects takeover segmentation (docs/take_over_data_format.md).
    """
    result = {
        "schema": BAG_SCHEMA,
        "schema_version": BAG_SCHEMA_VERSION,
        "parser_tag": PARSER_VERIFIED_TAG,
        "ok": False,
        "bag_name": bag_name or ("cerebellum_" + str(task_id)),
        "file": "",
        "size_bytes": 0,
        "topics": {},
        "log_topics": {},
        "error": "",
    }
    if include_source:
        result["profile"] = "collection"
    imports = _load_rosbags()
    if imports is None:
        result["error"] = "rosbags not installed; standard bag skipped"
        return result
    Writer, stores, get_typestore = imports
    try:
        typestore = get_typestore(stores.ROS2_HUMBLE)
    except Exception as exc:  # noqa: BLE001
        result["error"] = "typestore init failed: %s: %s" % (type(exc).__name__, exc)
        return result

    samples = list(samples or [])
    if episode is None:
        try:
            with open(os.path.join(package_dir, "native_episode.json"), "rb") as handle:
                episode = json.load(handle)
        except (OSError, ValueError):
            episode = None
    if not instruction and isinstance(episode, dict):
        instruction = str(episode.get("instruction") or "")
    base_ts = _int_or_none(started_ms)
    if base_ts is None and isinstance(episode, dict):
        base_ts = _int_or_none(episode.get("started_at_unix_ms"))
    if base_ts is None:
        base_ts = 0

    pace = ArchivePacer()
    try:
        messages, stats = _collect_messages(package_dir, samples, episode, pace=pace, include_source=include_source)
    except Exception as exc:  # noqa: BLE001
        result["error"] = "collect failed: %s: %s" % (type(exc).__name__, exc)
        return result
    import native_simulation_video
    project_time = native_simulation_video.event_time_mapper(package_dir, samples)
    source_base_ts = base_ts
    if project_time:
        import recording_clock
        native_clock = recording_clock.metadata(package_dir)
        result.update(time_basis='simulation', source_started_at_unix_ms=source_base_ts,
                      exposure_alignment='native_physics_step')
        base_ts = 0
    log_count = {}
    log_messages = []
    for topic, ts_ms, text in _iter_log_messages(package_dir, source_base_ts, include_source=include_source):
        log_messages.append((topic, project_time(ts_ms) if project_time else ts_ms, {"kind": "string", "data": text}))
        log_count[topic] = log_count.get(topic, 0) + 1
    all_messages = list(messages) + log_messages
    if not any(stats.get(topic) for _, topic, _, _ in CAMERA_SPECS):
        result["error"] = "no camera frames collected; bag would be unparseable"
        return result

    if include_source:
        required = [topic for _, topic, _, _ in CAMERA_SPECS]
        required += list(_JOINT_TOPICS.values()) + list(_END_POSE_TOPICS.values()) + list(_GRIPPER_TOPICS.values())
        missing = [topic for topic in required if not stats.get(topic)]
        if missing:
            result["error"] = "missing training streams: " + ", ".join(missing)
            return result

    # ---- Gap3 optional topics: runtime instruction / diversity / take_over ----
    end_ts = native_clock["elapsed_s"]*1000 if project_time else _int_or_none(ended_ms)
    if end_ts is None:
        end_ts = max(base_ts,
                     max((ts for _, ts, _ in all_messages), default=base_ts))
    optional_count = {}
    for topic, ts_ms, payload in _instruction_event_messages(
            instruction, base_ts, end_ts):
        all_messages.append((topic, ts_ms, payload))
        optional_count[topic] = optional_count.get(topic, 0) + 1
    diversity = _diversity_document(
        dict(metadata or {}, instruction=instruction))
    if diversity is not None:
        all_messages.append((_DIVERSITY_TOPIC, base_ts, {
            "kind": "string",
            "data": json.dumps(diversity, ensure_ascii=False)}))
        optional_count[_DIVERSITY_TOPIC] = 1
    sessions = _takeover_sessions(package_dir)
    if project_time:
        sessions = [(project_time(begin), project_time(end), source)
                    for begin, end, source in sessions]
    take_over_result = _take_over_messages(sessions, base_ts, end_ts)
    if take_over_result:
        take_over_stream, clamped_sessions = take_over_result
    else:
        take_over_stream, clamped_sessions = [], []
    if take_over_stream and bag_name is None:
        # Takeover segmentation runs through the parser's take_over branch:
        # the file-name marker drives mode selection. Sessions are already
        # clamped to [base_ts, end_ts] by the stream builder.
        result["bag_name"] += TAKE_OVER_NAME_MARKER
        result["take_over_sessions"] = [
            {"begin_unix_ms": b, "end_unix_ms": e, "trigger_source": s}
            for b, e, s in clamped_sessions]
    for topic, ts_ms, payload in take_over_stream:
        all_messages.append((topic, ts_ms, payload))
        optional_count[topic] = optional_count.get(topic, 0) + 1

    if replacing_raw_bag:
        # A new filename keeps previously published downloads and upload
        # receipts tied to the exact bytes they were created for.
        result["bag_name"] += "-compact"

    staging = os.path.join(package_dir, result["bag_name"])
    tar_path = os.path.join(package_dir, result["bag_name"] + ".tar")
    partial_tar = tar_path + ".part"
    try:
        try:
            os.unlink(partial_tar)
        except FileNotFoundError:
            pass
        shutil.rmtree(staging, ignore_errors=True)
        instruction_written = _write_bag(
            staging, all_messages, instruction, base_ts, typestore, Writer, pace=pace)
        if instruction_written:
            stats[_INSTRUCTION_TOPIC] = 1
        # tar contract (data_parse_ros2.py extract_file): the inner directory
        # name must equal the tar file name without extension.
        with open(partial_tar, "wb") as handle:
            with tarfile.open(fileobj=_PacedTarOutput(handle, pace), mode="w|",
                              bufsize=1024 * 1024) as archive:
                archive.add(staging, arcname=result["bag_name"])
        size_bytes = os.path.getsize(partial_tar)
        os.replace(partial_tar, tar_path)
        result["topics"] = stats
        result["log_topics"] = log_count
        if optional_count:
            result["optional_topics"] = optional_count
        result["ok"] = True
        result["file"] = os.path.basename(tar_path)
        result["size_bytes"] = size_bytes
    except Exception as exc:  # noqa: BLE001
        result["error"] = "write failed: %s: %s" % (type(exc).__name__, exc)
    finally:
        try:
            os.unlink(partial_tar)
        except OSError:
            pass
        if not keep_dir:
            shutil.rmtree(staging, ignore_errors=True)
    return result

# ---------------------------------------------------------------------------
# 可选话题增强（Gap3）：runtime 指令事件 / diversity 业务标签 / take_over 分段
# ---------------------------------------------------------------------------

_INSTRUCTION_EVENT_TOPIC = "/instruction_runtime_event"
_DIVERSITY_TOPIC = "/diversity_data"
_TAKE_OVER_TOPIC = "/take_over_data"
TAKE_OVER_NAME_MARKER = "@TAKE_OVER_MODE@"

# diversity 随包的业务标签键（空值不落）。
_DIVERSITY_METADATA_KEYS = (
    "task", "detail", "run_mode", "vla_backend",
    "card_id", "operator_id", "grounding_id",
)


def _instruction_event_messages(instruction, base_ts_ms, end_ts_ms):
    """Emit one init_default runtime instruction event per episode.

    /instruction_runtime_event（std_msgs/String JSON）优先于 /instruction_data
    构建帧区间；单指令 run 一条 init_default 即覆盖全程。
    """
    if not instruction:
        return []
    start_ns = _ms_to_ns(base_ts_ms)
    return [(_INSTRUCTION_EVENT_TOPIC, base_ts_ms, {
        "kind": "string",
        "data": json.dumps({
            "event_type": "init_default",
            "instruction": str(instruction),
            "effective_timestamp_ns": start_ns,
        }, ensure_ascii=False)})]


def _diversity_document(metadata):
    """business tags -> diversity.json["diversity"]（/diversity_data String JSON）。

    make_report 不消费该键，内容为自由 JSON；空值键不落，整块为空时返回 None。
    """
    doc = {"source": "cerebellum"}
    for key in _DIVERSITY_METADATA_KEYS:
        value = (metadata or {}).get(key)
        if value not in (None, ""):
            doc[key] = value
    instruction = (metadata or {}).get("instruction")
    if instruction:
        doc["instruction"] = instruction
    return doc if len(doc) > 1 else None


def _takeover_sessions(package_dir):
    """Parse takeover.jsonl into [(begin_ms, end_ms)] 已闭环会话。

    会话起点 = takeover_activated 的 active_at_unix_ms（缺失退
    pressed_at_unix_ms / 事件落盘时刻）；终点 = takeover_resumed_model 的
    teleop_stopped_at_unix_ms（遥操物理退出时刻，缺失退落盘时刻）。
    从未激活的会话（发起失败/激活前取消）不产区间——模型驱动权没让出过。
    """
    path = os.path.join(package_dir, "takeover.jsonl")
    if not os.path.isfile(path):
        return []
    sessions = {}
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return []
    with handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            event = str(row.get("event") or "")
            session_id = str(row.get("session_id") or "")
            if not session_id:
                continue
            bucket = sessions.setdefault(session_id, {})
            if event == "takeover_activated":
                begin = (_int_or_none(row.get("active_at_unix_ms"))
                         or _int_or_none(row.get("pressed_at_unix_ms"))
                         or _int_or_none(row.get("timestamp_unix_ms")))
                if begin is not None:
                    bucket["begin"] = begin
                source = row.get("source")
                if source:
                    bucket["source"] = str(source)
            elif event == "takeover_resumed_model":
                end = (_int_or_none(row.get("teleop_stopped_at_unix_ms"))
                       or _int_or_none(row.get("timestamp_unix_ms")))
                if end is not None:
                    bucket["end"] = end
    result = []
    for bucket in sessions.values():
        begin, end = bucket.get("begin"), bucket.get("end")
        if begin is not None and end is not None and end > begin:
            result.append((begin, end, bucket.get("source") or "human"))
    result.sort(key=lambda item: item[0])
    return result


def _take_over_messages(sessions, started_ms, ended_ms):
    """Build the strictly alternating infer/takeOver /take_over_data stream.

    契约（rosbag-parse docs/take_over_data_format.md v260908.01）：
    start(mode) -> end(mode) 严格闭环、同对 modeType 一致、不得嵌套；
    边界时间 = 各消息的 bag 时间（std_msgs/String 用 receive_time 语义，
    写入时刻即事件时刻）。接管触发一律 human（平台接管由操作员发起）。
    """
    if not sessions or ended_ms <= started_ms:
        return []
    messages = []

    def emit(ts_ms, payload):
        messages.append((_TAKE_OVER_TOPIC, int(ts_ms), {
            "kind": "string",
            "data": json.dumps(payload, ensure_ascii=False)}))

    def infer_segment(a_ms, b_ms):
        if b_ms <= a_ms:
            return
        emit(a_ms, {"action": "start", "modeType": "infer"})
        emit(b_ms, {"action": "end", "modeType": "infer"})

    cursor = int(started_ms)
    emitted = 0
    clamped = []
    for begin, end, source in sessions:
        begin = max(int(begin), cursor)
        end = min(int(end), int(ended_ms))
        if end <= begin:
            continue
        infer_segment(cursor, begin)
        emit(begin, {"action": "start", "modeType": "takeOver",
                     "triggerSource": source})
        emit(begin, {"action": "event",
                     "eventType": "human_take_over",
                     "result": "entered_takeover"})
        emit(end, {"action": "end", "modeType": "takeOver"})
        emitted += 1
        clamped.append((begin, end, source))
        cursor = end
    infer_segment(cursor, int(ended_ms))
    if not emitted:
        return []
    return messages, clamped
