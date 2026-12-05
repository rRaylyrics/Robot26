import errno
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import zipfile

import pytest
import recordings


def package(tmp_path):
    root = tmp_path / 'task'
    root.mkdir()
    (root / 'manifest.json').write_text(json.dumps({'status': 'ready'}))
    (root / 'state.json').write_text('{"samples":[]}')
    return root


def test_concurrent_downloads_publish_one_complete_archive(tmp_path, monkeypatch):
    root = package(tmp_path)
    build = recordings._build_package_zip
    calls = []
    def count(*args, **kwargs):
        calls.append(args[1])
        return build(*args, **kwargs)
    monkeypatch.setattr(recordings, '_build_package_zip', count)
    def download(_):
        target = recordings._ensure_full_package_zip(str(root), 'task')
        with zipfile.ZipFile(target) as archive:
            assert archive.testzip() is None
            assert json.loads(archive.read('manifest.json'))['status'] == 'ready'
        return target
    with ThreadPoolExecutor(8) as pool:
        targets = list(pool.map(download, range(16)))
    assert len(set(targets)) == len(calls) == 1
    assert not list(tmp_path.glob('.download-*'))


def test_disk_full_keeps_previous_archive_and_retry_recovers(tmp_path, monkeypatch):
    root = package(tmp_path)
    target = Path(recordings._ensure_full_package_zip(str(root), 'task'))
    previous = target.read_bytes()
    # An active package always needs a fresh snapshot, even if a ZIP exists.
    (root / 'manifest.json').write_text(json.dumps({'status': 'finalizing'}))
    build = recordings._build_package_zip
    def disk_full(_root, staging, **kwargs):
        Path(staging).write_bytes(b'partial ZIP')
        raise OSError(errno.ENOSPC, 'injected disk full')
    monkeypatch.setattr(recordings, '_build_package_zip', disk_full)
    with pytest.raises(OSError, match='disk full'):
        recordings._ensure_full_package_zip(str(root), 'task')
    assert target.read_bytes() == previous
    assert not list(tmp_path.glob('.download-*'))
    monkeypatch.setattr(recordings, '_build_package_zip', build)
    (root / 'manifest.json').write_text(json.dumps({'status': 'error', 'errors': ['encoding failed']}))
    target = recordings._ensure_full_package_zip(str(root), 'task')
    with zipfile.ZipFile(target) as archive:
        assert json.loads(archive.read('manifest.json'))['errors'] == ['encoding failed']


def test_manifest_changed_during_build_is_not_cached(tmp_path, monkeypatch):
    root = package(tmp_path)
    build = recordings._build_package_zip
    calls = []
    def changed(*args, **kwargs):
        result = build(*args, **kwargs)
        calls.append(True)
        if len(calls) == 1:
            (root / 'manifest.json').write_text(json.dumps({'status': 'error', 'errors': ['late failure']}))
        return result
    monkeypatch.setattr(recordings, '_build_package_zip', changed)
    target = recordings._ensure_full_package_zip(str(root), 'task')
    with zipfile.ZipFile(target) as archive:
        assert json.loads(archive.read('manifest.json'))['errors'] == ['late failure']
    assert len(calls) == 2
    assert not list(tmp_path.glob('.download-*'))


def test_new_zip_yields_to_execution_and_cached_download_stays_available(tmp_path, monkeypatch):
    root = package(tmp_path)
    monkeypatch.setattr(recordings, "_download_idle_probe", lambda: 0)
    with pytest.raises(recordings.ArchiveBusy, match="机器人正在执行"):
        recordings._ensure_full_package_zip(str(root), "task")
    assert not list(tmp_path.glob(".download-*"))
    monkeypatch.setattr(recordings, "_download_idle_probe", lambda: float("inf"))
    target = recordings._ensure_full_package_zip(str(root), "task")
    monkeypatch.setattr(recordings, "_download_idle_probe", lambda: 0)
    assert recordings._ensure_full_package_zip(str(root), "task") == target
