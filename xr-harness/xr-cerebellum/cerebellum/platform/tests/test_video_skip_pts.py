"""Decode actual media, rather than accepting matching timestamp metadata."""
import copy
import json
from pathlib import Path
from unittest import mock

import av
import numpy as np
from PIL import Image
import recordings
import replay_timeline
import validators


def test_encoded_video_pts_follow_cut_axis_and_keep_source_time(tmp_path):
    stamps=[1000000,1000033,1000066,1016678,1016711,1016744]
    samples=[]
    for i,stamp in enumerate(stamps):
        path=tmp_path/f'frames/{i}'
        path.mkdir(parents=True)
        Image.fromarray(np.full((16,24,3),i*30,dtype=np.uint8)).save(path/'camera_front.jpg')
        samples.append({'timestamp_unix_ms':stamp,'path':f'frames/{i}'})
    original=copy.deepcopy(samples)
    ranges=[{'start_ms':1000066,'end_ms':1016678,'kinds':['pause']}]
    ctx={'record_skip_windows':{'flags':{'pause':True},'ranges':ranges}}
    kept,fps=recordings._apply_video_skip(samples,ctx)
    meta=recordings._encode_camera_video_vfr_pyav(str(tmp_path),'front',kept,fps,stamps[0])
    assert meta and meta['time_axis']=='compressed'
    with av.open(str(tmp_path/'front.mp4')) as video:
        pts=[float(frame.time)*1000 for frame in video.decode(video=0)]
    expected=[0,33,66,99,132]
    assert len(pts)==len(expected)
    assert max(abs(a-b) for a,b in zip(pts,expected))<=1
    assert samples==original
    assert meta['frame_sample_ms']==[s['timestamp_unix_ms'] for s in kept]
    manifest={'videos':{'front':meta},'video':recordings._record_skip_manifest_block(ctx)}
    timeline=replay_timeline.build_timeline('test',{'started_at':1000,'ended_at':1018},[],[],[],[],manifest,{'samples':samples})
    assert timeline['video_skip']['ranges']==ranges
    # Old media retains absolute PTS despite removed images: disable UI compression.
    del meta['time_axis']
    legacy=replay_timeline.build_timeline('test',{'started_at':1000,'ended_at':1018},[],[],[],[],manifest,{'samples':samples})
    assert legacy['video_skip']['ranges']==[]


def test_alignment_report_rejects_index_fallback_but_accepts_vfr():
    stamps = [1000, 1033, 2033]
    ranges = [(1100, 2000)]
    base = {
        "frames": 3, "fps": 30.0, "t0_unix_ms": 1000,
        "frame_sample_ms": stamps,
    }
    index = recordings._video_alignment_report(
        {"front": {**base, "placement": "index"}}, ranges)
    assert index["checked"] is True
    assert index["ok"] is False
    assert index["max_error_ms"] > 1.0
    assert index["failures"] == ["front"]

    vfr = recordings._video_alignment_report(
        {"front": {**base, "placement": "vfr", "time_axis": "compressed"}},
        ranges)
    assert vfr["checked"] is True
    assert vfr["ok"] is True
    assert vfr["max_error_ms"] <= 1.0


def test_alignment_report_does_not_fake_ok_without_sample_timestamps():
    report = recordings._video_alignment_report(
        {"front": {"frames": 3, "fps": 30.0, "placement": "index"}}, [])
    assert report["checked"] is False
    assert report["ok"] is None
    assert report["cameras"]["front"]["checked"] is False


def test_alignment_report_carries_vfr_fallback_reason():
    stamps = [1000, 1033, 1066]
    report = recordings._video_alignment_report(
        {"front": {
            "frames": 3, "fps": 30.0, "placement": "index",
            "t0_unix_ms": 1000, "frame_sample_ms": stamps,
            "vfr_fallback": {"reason": "ArgumentError: Invalid argument",
                             "placement": "index"},
        }}, [])
    entry = report["cameras"]["front"]
    assert entry["vfr_fallback"]["reason"] == "ArgumentError: Invalid argument"
    assert entry["checked"] is True


def test_finalize_marks_alignment_failure_error_instead_of_ready(tmp_path):
    """Index/CFR fallback with a skip window must not leave the package ready."""
    ranges = [{"start_ms": 1100, "end_ms": 2000, "kinds": ["pause"]}]
    stamps = [1000, 1033, 2033]
    videos = {camera: {
        "url_name": camera + ".mp4", "frames": 3, "fps": 30.0,
        "placement": "index", "t0_unix_ms": 1000,
        "frame_sample_ms": stamps, "placeholder_frames": 0,
    } for camera in ("front", "left", "right")}
    package = tmp_path / "run-align"
    package.mkdir()
    ctx = {
        "task_id": "run-align", "package_dir": str(package),
        "started_ms": 1000, "ended_ms": 3000, "record_video": True,
        "auto_upload": False, "record_skip_windows": {"ranges": ranges},
    }
    with mock.patch.object(recordings, "_encode_videos_in_subprocess",
                           return_value=(videos, None, None)):
        manifest = recordings._finalize_package(ctx, lambda _task_id: {})
    assert manifest["status"] == "error"
    assert any("时间轴对齐失败" in error for error in manifest["errors"])
    alignment = manifest["video"]["alignment"]
    assert alignment["checked"] is True
    assert alignment["ok"] is False
    assert alignment["sample_axis"] == "compressed_sample"
    assert alignment["failures"] == ["front", "left", "right"]


def test_video_frame_validation_excludes_only_declared_cut_samples(tmp_path):
    samples=[{'timestamp_unix_ms':1000+i*100,'path':f'frames/{i}'} for i in range(10)]
    manifest={'videos':{c:{'frames':7} for c in ('front','left','right')},
              'video':{'skip':{'ranges':[{'start_ms':1300,'end_ms':1600}]}}}
    result=validators.camera_frame_count(tmp_path,samples=samples,manifest=manifest)
    assert result['ok'] and result['expected']==7
    manifest['videos']['right']['frames']=5
    assert not validators.camera_frame_count(tmp_path,samples=samples,manifest=manifest)['ok']
