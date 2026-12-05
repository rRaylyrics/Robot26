"""Import a completed System0 recording through public RPCs, never shared paths."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import time
import zipfile

from google.protobuf.json_format import MessageToDict
from cerebellum_robot.motion_pb2 import GetRecordArtifactsRequest, DownloadRecordArtifactRequest


def collect(stub, token, task_id, package_dir, *, timeout_s=180):
    deadline = time.monotonic() + timeout_s
    while True:
        info = stub.GetRecordArtifacts(GetRecordArtifactsRequest(recording_token=token), timeout=5)
        if info.task_id != task_id:
            raise RuntimeError("System0 recording belongs to a different task")
        if info.status in {"ready", "error"}:
            break
        if info.status not in {"recording", "finalizing"}:
            raise RuntimeError("invalid System0 recording export status")
        if time.monotonic() >= deadline:
            raise TimeoutError("System0 recording export is still finalizing")
        time.sleep(.1)
    if info.error or info.status != "ready":
        raise RuntimeError(info.error or "System0 recording failed")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", info.recording_id):
        raise RuntimeError("invalid recording ID")
    candidates = [a for a in info.artifacts if a.media_type == "application/vnd.system0.recording+zip"]
    if len(candidates) != 1:
        raise RuntimeError("expected one portable System0 device recording")
    artifact = candidates[0]
    if not 0 < artifact.size_bytes <= 50 * 1024 ** 3 or not re.fullmatch(r"[a-f0-9]{64}", artifact.sha256):
        raise RuntimeError("invalid recording artifact size or checksum")
    directory = Path(package_dir) / "system0"
    directory.mkdir(exist_ok=True)
    archive = directory / "device.zip.partial"
    imported = directory / ".import"
    if imported.exists():
        shutil.rmtree(imported)
    imported.mkdir()
    try:
        digest, offset = hashlib.sha256(), 0
        stream = stub.DownloadRecordArtifact(DownloadRecordArtifactRequest(
            recording_token=token, artifact_id=artifact.artifact_id), timeout=timeout_s)
        try:
            with archive.open("wb") as target:
                for chunk in stream:
                    if chunk.offset != offset or not chunk.data or offset + len(chunk.data) > artifact.size_bytes:
                        raise RuntimeError("invalid recording download sequence or size")
                    target.write(chunk.data)
                    digest.update(chunk.data)
                    offset += len(chunk.data)
        finally:
            if hasattr(stream, "cancel"):
                stream.cancel()
        if offset != artifact.size_bytes or digest.hexdigest() != artifact.sha256:
            raise RuntimeError("recording download checksum/size mismatch")
        with zipfile.ZipFile(archive) as source:
            size, names = 0, set()
            for entry in source.infolist():
                name = PurePosixPath(entry.filename)
                if (entry.filename in names or name.is_absolute() or ".." in name.parts
                        or "\\" in entry.filename or str(name) != entry.filename
                        or stat.S_ISLNK(entry.external_attr >> 16)
                        or not (entry.filename == "device.json" or re.fullmatch(
                            r"samples/sample-\d+-\d+/(sample\.json|camera_(front|left|right)\.jpg|depth\.bin)", entry.filename))):
                    raise RuntimeError("unsafe or unsupported device recording entry")
                size += entry.file_size
                if size > 50 * 1024 ** 3:
                    raise RuntimeError("device recording expands beyond size limit")
                names.add(entry.filename)
            for entry in source.infolist():
                dest = imported / entry.filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                with source.open(entry) as incoming, dest.open("wb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing)
        device = json.loads((imported / "device.json").read_text())
        if (device.get("schema") != "system0-recording-v1" or device.get("task_id") != task_id
                or device.get("recording_id") != info.recording_id):
            raise RuntimeError("device recording manifest identity mismatch")
        metadata = MessageToDict(info, preserving_proto_field_name=True)
        # Two clock domains are preserved. Equal Unix epochs do not imply synchronized clocks.
        metadata["clock_synchronized"] = bool(device.get("clock_synchronized", False))
        (directory / "recording.json").write_text(json.dumps(metadata, ensure_ascii=False))
        (directory / "device.json").write_text(json.dumps(device, ensure_ascii=False))
        return metadata, imported / "samples"
    except BaseException:
        shutil.rmtree(imported, ignore_errors=True)
        raise
    finally:
        archive.unlink(missing_ok=True)
