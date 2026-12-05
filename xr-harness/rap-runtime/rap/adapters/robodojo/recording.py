"""Stream RGB frames to bounded-memory encoders; called only in the recorder process."""
from contextlib import suppress
import base64
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import uuid


class Recording:
    def __init__(self, root, episode_id, fps, *, keyframes=False):
        if not shutil.which("ffmpeg"):
            raise RuntimeError("recording requires ffmpeg with libx264")
        self.directory = Path(root) / uuid.uuid4().hex
        self.directory.mkdir(parents=True)
        self.episode_id, self.fps = episode_id, fps
        self.writers, self.sizes, self.counts, self.files = {}, {}, {}, []
        self.error = ""
        self.finished = False
        self.trace = None
        self.trace_file = None
        self.with_keyframes = keyframes
        self.keyframes, self.keyframe_error = [], ""

    @property
    def active(self):
        return not self.finished and not self.error

    def info(self):
        status = "recording"
        if self.finished:
            status = "saved" if self.files else "empty"
        return dict(recording_id=self.directory.name, episode_id=self.episode_id,
                    status="failed" if self.error else status,
                    error=self.error, fps=self.fps, timebase="simulation",
                    frames=dict(self.counts), files=list(self.files),
                    directory=str(self.directory), manifest=str(self.directory / "recording.json"),
                    **({"state_trace": dict(self.trace)} if self.trace else {}),
                    **(dict(keyframes=list(self.keyframes), keyframe_error=self.keyframe_error)
                       if self.with_keyframes else {}))

    def start_trace(self, action_id, raw, expected_step, parent=None):
        path = self.directory / "states.jsonl.gz"
        self.trace = dict(path=str(path), status="recording", frames=0,
                          start_step=expected_step, end_step=expected_step)
        try:
            self.trace_file = gzip.open(path, "wt", encoding="utf-8", compresslevel=1)
        except OSError as exc:
            self.trace.update(status="failed", error=str(exc))
            return
        self.write_state(raw, None, dict(schema_version=2, parent=parent, action_id=action_id,
                         recording_id=self.directory.name, **raw.get("episode_metadata", {})))

    def write_state(self, raw, index, metadata=None):
        if not self.trace or self.trace["status"] != "recording":
            return
        try:
            env = raw["env"]
            step = env["steps"]
            expected = self.trace["start_step"] if index is None else self.trace["end_step"] + 1
            if step != expected or env["episode_id"] != self.episode_id:
                raise ValueError(f"expected step {expected} of {self.episode_id}, got {step} of {env['episode_id']}")
            scene = raw["scene"]
            if "error" in scene:
                raise ValueError(scene["error"])
            row = dict(frame_index=index, timestamp_unix_ns=raw["timestamp_unix_ns"],
                       env=env, arms=raw["arms"], **scene, **(metadata or {}))
            if index is not None:
                row["drive"] = raw.get("drive")
            self.trace_file.write(json.dumps(row, allow_nan=False, default=lambda x: x.tolist(), separators=(",", ":")) + "\n")
            self.trace["end_step"] = step
            self.trace["frames"] += int(index is not None)
        except Exception as exc:
            self.trace.update(status="failed", error=str(exc))

    def _keyframes(self):
        """Decode the saved clip, not a later camera snapshot. Bound RPC image bytes."""
        import cv2
        frames = []
        for video in self.files:
            capture = cv2.VideoCapture(video['path'])
            try:
                count = video['frames']
                for index in sorted({0, (count - 1) // 2, count - 1}):
                    capture.set(cv2.CAP_PROP_POS_FRAMES, index)
                    ok, frame = capture.read()
                    if not ok:
                        raise RuntimeError(f"cannot decode {video['camera']} frame {index}")
                    h, w = frame.shape[:2]
                    if w > 480:
                        frame = cv2.resize(frame, (480, round(h * 480 / w)))
                    ok, encoded = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
                    if not ok:
                        raise RuntimeError('cannot encode keyframe')
                    data = encoded.tobytes()
                    frames.append(dict(camera=video['camera'], frame_index=index, time_s=index / self.fps,
                        mime_type='image/jpeg', sha256=hashlib.sha256(data).hexdigest(),
                        data_base64=base64.b64encode(data).decode()))
            finally:
                capture.release()
        if sum(len(f['data_base64']) for f in frames) > 2_000_000:
            raise RuntimeError('keyframe payload exceeds 2 MB')
        return frames

    def append(self, frames):
        if not self.active:
            raise RuntimeError("recording is not active")
        if not frames or (self.writers and frames.keys() != self.writers.keys()):
            raise ValueError("recording camera set changed")
        for name, rgb in frames.items():
            if not name.replace(".", "_").isidentifier() or rgb.dtype.name != "uint8" or rgb.ndim != 3 or rgb.shape[2] != 3:
                raise ValueError("recording requires named uint8 RGB cameras")
            size = (rgb.shape[1], rgb.shape[0])
            if name not in self.writers:
                with (self.directory / (name + ".log")).open("wb") as log:
                    writer = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-y",
                        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{size[0]}x{size[1]}",
                        "-r", str(self.fps), "-i", "pipe:0", "-an", "-c:v", "libx264",
                        "-threads", "1", "-preset", "ultrafast", "-tune", "zerolatency",
                        "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", str(self.directory / (name + ".partial.mp4"))],
                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log)
                self.writers[name], self.sizes[name], self.counts[name] = writer, size, 0
            if size != self.sizes[name]:
                raise ValueError(f"recording dimensions changed: {name}")
            self.writers[name].stdin.write(rgb.tobytes())
            self.counts[name] += 1

    def _close_inputs(self):
        for writer in self.writers.values():
            with suppress(OSError):
                writer.stdin.close()

    def fail(self, error):
        self.error = str(error)
        self._close_inputs()

    def stop(self, expected_end=None):
        if self.finished:
            return self.info()
        self._close_inputs()
        for name, writer in self.writers.items():
            temporary = self.directory / (name + ".partial.mp4")
            destination = self.directory / (name + ".mp4")
            try:
                if writer.wait(timeout=30) != 0:
                    raise RuntimeError(f"encoder failed; see {name}.log")
                if not self.counts[name] or temporary.stat().st_size == 0:
                    raise RuntimeError("empty encoded video")
                temporary.replace(destination)
                self.files.append(dict(camera=name, path=str(destination), mime_type="video/mp4",
                    frames=self.counts[name], duration_s=self.counts[name] / self.fps,
                    size_bytes=destination.stat().st_size))
            except Exception as exc:
                self.error = self.error or f"could not save {name}: {exc}"
                writer.kill()
                writer.wait()
                # Keep partial data and encoder logs; never label them saved.
        if self.writers and not self.files:
            self.error = self.error or "no frames saved"
        if self.trace:
            try:
                if self.trace_file:
                    self.trace_file.close()
                if self.trace["status"] == "recording":
                    complete = (not self.error and self.trace["frames"] == max(self.counts.values(), default=0)
                                and (expected_end is None or self.trace["end_step"] == expected_end))
                    self.trace["status"] = "saved" if complete else "incomplete"
            except OSError as exc:
                self.trace.update(status="failed", error=str(exc))
        self.finished = True
        if self.with_keyframes and self.files:
            try:
                self.keyframes = self._keyframes()
            except Exception as exc:
                # A visual failure must never relabel or repeat completed motion.
                self.keyframe_error = str(exc)
        result = self.info()
        try:
            (self.directory / "recording.json").write_text(json.dumps(result, indent=2) + "\n")
        except OSError as exc:
            self.error = f"could not save recording manifest: {exc}"
            raise
        return result
