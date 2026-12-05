"""Optional GetObs publisher for adapters without native encoded video.

The wire schema is loaded into an isolated descriptor pool. This supports old
simulator protobuf runtimes without importing incompatible generated stubs.
"""
import base64
import os
from pathlib import Path
import select
import subprocess
import threading
import time

import grpc
from google.protobuf import descriptor_pool, message_factory

from .media import stop_process


def observation_types():
    pool = descriptor_pool.DescriptorPool()
    pool.AddSerializedFile(base64.b64decode((Path(__file__).parent / "motion_descriptor.b64").read_text()))
    def message(name):
        desc = pool.FindMessageTypeByName("cerebellum.motion.v1." + name)
        if hasattr(message_factory, "GetMessageClass"):
            return message_factory.GetMessageClass(desc)
        return message_factory.MessageFactory(pool).GetPrototype(desc)
    return message("GetObsRequest"), message("RobotObservation")


class ObservationPublisher:
    def __init__(self, manifest, config, rtsp_port):
        self.cameras = manifest["cameras"]
        self.config, self.port = config, rtsp_port
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="adapter-observation-video", daemon=True)
        self.thread.start()

    def _run(self):
        processes, stamps = {}, {}
        request, response = observation_types()
        fps = float(self.config.get("fps", 10))
        if not 0.5 <= fps <= 30:
            return
        with grpc.insecure_channel(self.config["motion_addr"], options=(
                ("grpc.max_receive_message_length", 16 * 1024 * 1024),)) as channel:
            get_obs = channel.unary_unary("/cerebellum.motion.v1.CerebellumMotion/GetObs",
                                         request_serializer=request.SerializeToString,
                                         response_deserializer=response.FromString)
            try:
                while not self.stop.is_set():
                    started = time.monotonic()
                    try:
                        observation = get_obs(request(rgb_only=True), timeout=1)
                        if observation.error:
                            raise RuntimeError(observation.error)
                        for camera in self.cameras:
                            path = camera["stream_path"]
                            image = getattr(observation, camera["id"])
                            # Do not turn a frozen sensor into a synthetic live
                            # video. Stop the publisher after one second stale.
                            stamp = (image.timestamp_unix_ms, bytes(image.data))
                            if not image.data or stamps.get(path, (None, 0))[0] == stamp:
                                if started - stamps.get(path, (None, 0))[1] > 1:
                                    stop_process(processes.pop(path, None))
                                continue
                            stamps[path] = (stamp, started)
                            process = processes.get(path)
                            if process is None or process.poll() is not None:
                                stop_process(process)
                                process = subprocess.Popen([
                                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                                    "-f", "image2pipe", "-framerate", str(fps), "-vcodec", "mjpeg", "-i", "pipe:0",
                                    "-an", "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast",
                                    "-tune", "zerolatency", "-pix_fmt", "yuv420p", "-g", str(round(fps)),
                                    "-bf", "0", "-f", "rtsp", "-rtsp_transport", "tcp",
                                    f"rtsp://127.0.0.1:{self.port}/{path}"],
                                    stdin=subprocess.PIPE, bufsize=0, start_new_session=True)
                                processes[path] = process
                                os.set_blocking(process.stdin.fileno(), False)
                            remaining = memoryview(image.data)
                            deadline = time.monotonic() + 0.5
                            while remaining and not self.stop.is_set():
                                if time.monotonic() > deadline:
                                    raise TimeoutError("video encoder is not consuming frames")
                                if select.select([], [process.stdin], [], 0.05)[1]:
                                    remaining = remaining[os.write(process.stdin.fileno(), remaining):]
                    except Exception:
                        for process in processes.values():
                            stop_process(process)
                        processes.clear()
                        self.stop.wait(0.5)
                    self.stop.wait(max(0, 1 / fps - (time.monotonic() - started)))
            finally:
                for process in processes.values():
                    stop_process(process)

    def close(self):
        self.stop.set()
        self.thread.join(timeout=8)
