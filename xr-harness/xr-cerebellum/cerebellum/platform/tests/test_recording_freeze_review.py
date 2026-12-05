"""Independent review gates for asynchronous recording teardown."""
import threading
import json
from types import SimpleNamespace
import pytest
import recordings

from observations.store import Store
from platform_recording import PlatformRecorder


def test_freeze_does_not_wait_on_sidecar_writer_lock(tmp_path):
    recorder=PlatformRecorder('old','robot-a',str(tmp_path))
    done=threading.Event()
    errors=[]
    def freeze():
        try: recorder.freeze()
        except BaseException as exc: errors.append(exc)
        finally: done.set()
    writer_lock=getattr(recorder,'_archive_io_lock',recorder.lock)
    writer_lock.acquire()
    thread=threading.Thread(target=freeze,daemon=True)
    try:
        thread.start()
        assert done.wait(.3), 'freeze waited on the sidecar writer lock'
    finally:
        writer_lock.release()
        thread.join(2)
    assert not errors


def test_frozen_recorder_allows_same_device_next_archive_before_finish(tmp_path):
    recorder=PlatformRecorder('old','robot-a',str(tmp_path))
    store=Store()
    recorder._shared_service=SimpleNamespace(store=store)
    recorder._archive_lease=store.acquire_archive_lease('robot-a')
    old=recorder._archive_lease
    try:
        recorder.freeze()
        new=store.acquire_archive_lease('robot-a')
        assert old in store.sealed_archives
        recorder._release_archive_lease()
        assert store.archive_leases['robot-a'] is new
    finally:
        store.close()


def test_same_id_cannot_replace_writer_before_old_finalizer_has_finished(tmp_path):
    task='primary-review-generation'
    recordings._recording_generation_begin(task,'old',tmp_path)
    try:
        recordings._recording_generation_writer_done(task,'old')
        with pytest.raises(recordings.RecordingGenerationConflict):
            recordings._recording_generation_begin(task,'new',tmp_path)
    finally:
        recordings._recording_generation_abort(task,'old')
        recordings._recording_generation_abort(task,'new')


def test_finalizer_end_does_not_free_package_with_a_stuck_old_writer(tmp_path):
    task='primary-review-stuck-generation'
    recordings._recording_generation_begin(task,'old',tmp_path)
    try:
        recordings._recording_generation_finalize_start(task,'old')
        recordings._recording_generation_finalize_end(task,'old')
        with pytest.raises(recordings.RecordingGenerationConflict):
            recordings._recording_generation_begin(task,'new',tmp_path)
    finally:
        recordings._recording_generation_abort(task,'old')
        recordings._recording_generation_abort(task,'new')


def test_deferred_queue_attempt_does_not_release_generation(tmp_path, monkeypatch):
    task='primary-review-deferred-generation'
    package=tmp_path/task
    package.mkdir()
    (package/'manifest.json').write_text(json.dumps({
        'status':'finalizing','record_request_id':'old'}))
    monkeypatch.setattr(recordings,'RECORDINGS_ROOT',str(tmp_path))
    monkeypatch.setattr(recordings,'_finalize_one',lambda *a,**k:{'deferred':True})
    recordings._recording_generation_begin(task,'old',package)
    recordings._recording_generation_writer_done(task,'old')
    recordings._recording_generation_finalize_start(task,'old')
    try:
        assert recordings.finalize_one(task)['deferred']
        assert recordings._RECORDING_GENERATIONS[task]['token']=='old'
    finally:
        recordings._recording_generation_abort(task,'old')
