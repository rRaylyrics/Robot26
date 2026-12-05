"""Durable on-demand standard-bag export using the recording finalizer."""

from __future__ import annotations

import os
import threading

from data_sources import json_store
from data_sources.data_root import data_path
from finalize_queue import FinalizeQueue

_lock = threading.Lock()
_queue = None
_idle_probe = None
_UPLOAD = "_bag_export_upload.json"
_upload_intent_lock = threading.Lock()


class _ExportQueue(FinalizeQueue):
    def _reopen_manifest(self, task_id, package_dir):
        # A fresh export never reopens the finished recording.
        pass


def default_queue():
    global _queue
    with _lock:
        if _queue is None:
            _queue = _ExportQueue(data_path("bag_export_queue"), worker=_export)
        return _queue


def run_worker(stop_event, idle_probe):
    global _idle_probe
    _idle_probe = idle_probe
    default_queue().run_worker(stop_event)


def deferred(manifest):
    return (manifest.get("bag_export") or {}).get("mode") == "on_demand"


def has_duplicate_raw_images(block):
    return any(topic.startswith("/cerebellum/source/camera_") and topic.endswith("/image_raw")
               for topic in (block or {}).get("topics", {}))


def ready_file(package_dir, manifest, *, include_legacy=False):
    block = manifest.get("standard_bag") or {}
    if not include_legacy and deferred(manifest) and has_duplicate_raw_images(block):
        return None
    name = block.get("file")
    if (not block.get("ok") or not isinstance(name, str)
            or not name.endswith(".tar") or os.path.basename(name) != name):
        return None
    path = os.path.join(package_dir, name)
    try:
        if os.path.isfile(path) and os.path.getsize(path) == block.get("size_bytes"):
            return path
    except OSError:
        pass
    return None


def status(task_id, package_dir, manifest):
    result = {"ok": True, "mode": "on_demand", "state": "not_requested"}
    if ready_file(package_dir, manifest):
        return {**result, "state": "ready", "standard_bag": manifest["standard_bag"]}
    job = default_queue().item(task_id)
    if job is not None and job["generation"] == (manifest.get("record_request_id") or ""):
        result["state"] = {"finalizing": "exporting", "done": "not_requested"}.get(
            job["state"], job["state"])
        if job["last_error"]:
            result["error"] = job["last_error"]
    return result


def _enqueue_upload(package_dir, task_id, bag, force, unhold):
    import upload_queue
    queue = upload_queue.default_queue()
    item = queue.enqueue(package_dir, bag["bag_name"], task_id=task_id, force=force, unhold=unhold)
    return {"item": item, "counts": queue.status().get("counts")}


def request(task_id, package_dir, manifest, *, upload=False, force=False, unhold=True):
    if manifest.get("recording_mode") == "log":
        return 409, {"ok": False, "error": "log recording has no training bag"}
    if not manifest.get("record_video"):
        return 404, {"ok": False, "error": "recording has no camera samples"}
    if manifest.get("status") not in ("ready", "error"):
        return 409, {"ok": False, "error": "recording is still finalizing"}
    generation = str(manifest.get("record_request_id") or "")
    with _upload_intent_lock:
        fresh = json_store.read_dict(os.path.join(package_dir, "manifest.json")) or {}
        if str(fresh.get("record_request_id") or "") != generation or not fresh:
            return 409, {"ok": False, "error": "recording package changed"}
        if ready_file(package_dir, fresh):
            payload = status(task_id, package_dir, fresh)
            if upload:
                payload.update(_enqueue_upload(package_dir, task_id, fresh["standard_bag"],
                                               force, unhold))
            return 200, payload
        if upload:
            path = os.path.join(package_dir, _UPLOAD)
            previous = json_store.read_dict(path) or {}
            if previous.get("generation") != generation:
                previous = {}
            json_store.write_json(path, {"generation": generation,
                                         "force": bool(force or previous.get("force")),
                                         "unhold": bool(unhold or previous.get("unhold"))})
        default_queue().enqueue(task_id, package_dir, generation=generation, force=True)
        return 202, status(task_id, package_dir, fresh)


def _export(task_id, package_dir):
    import recordings

    path = os.path.join(package_dir, "manifest.json")
    intent_path = os.path.join(package_dir, _UPLOAD)
    manifest = json_store.read_dict(path) or {}
    job = default_queue().item(task_id)
    generation = str(manifest.get("record_request_id") or "")
    if not job or job["generation"] != generation:
        return {"ok": True}
    if manifest.get("status") not in ("ready", "error"):
        return {"ok": False, "deferred": True, "error": "recording still finalizing"}
    try:
        recordings._recording_generation_begin(task_id, generation, package_dir)
    except recordings.RecordingGenerationConflict:
        return {"ok": False, "deferred": True, "error": "recording package is busy"}
    try:
        manifest = json_store.read_dict(path) or {}
        if str(manifest.get("record_request_id") or "") != generation:
            return {"ok": True}
        if not ready_file(package_dir, manifest):
            ctx = recordings._finalize_rebuild_ctx(package_dir)
            if not ctx or not ctx.get("samples"):
                return {"ok": False, "error": "recording has no exportable samples"}
            ctx.update(bag_only=True, skip_encode=True, defer_standard_bag=False)
            _, _, error = recordings._encode_videos_in_subprocess(
                package_dir, ctx["samples"], ctx, ctx["ended_ms"], idle_probe=_idle_probe)
            bag = ctx.get("standard_bag") or {}
            if not bag.get("ok"):
                return {"ok": False, "error": error or bag.get("error") or "standard bag export failed"}
            manifest = json_store.read_dict(path) or {}
            manifest["standard_bag"] = bag
            manifest["files"] = {**(manifest.get("files") or {}), "standard_bag_tar": bag["file"]}
            if isinstance(manifest.get("package_bytes"), int):
                manifest["package_bytes"] += bag["size_bytes"]
            validation = (manifest.get("validation") or {}).get("validators")
            if isinstance(validation, dict):
                import validators
                validation["standard_bag"] = validators.standard_bag(package_dir, manifest=manifest)
            json_store.write_json(path, manifest)
            recordings._remove_quiet(os.path.join(package_dir, recordings._FINALIZE_STANDARD_BAG_NAME))
        with _upload_intent_lock:
            intent = json_store.read_dict(intent_path) or {}
            if intent and intent.get("generation") == generation:
                _enqueue_upload(package_dir, task_id, manifest["standard_bag"],
                                bool(intent.get("force")), bool(intent.get("unhold")))
                recordings._remove_quiet(intent_path)
        return {"ok": True}
    finally:
        recordings._recording_generation_abort(task_id, generation)
