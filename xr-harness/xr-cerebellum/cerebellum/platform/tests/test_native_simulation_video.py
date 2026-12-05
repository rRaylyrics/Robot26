import json
from pathlib import Path

import av
import pytest
from PIL import Image

import native_simulation_video as native
import recordings


def episode(tmp_path, count=5, steps=None):
    clock = dict(kind='simulation',status='ready',frozen=True,episode_id='a',
        origin_simulation_time_s=1.,simulation_time_s=1+4/30,elapsed_s=4/30)
    (tmp_path/'recording_clock.json').write_text(json.dumps(clock))
    samples=[]
    for i,step in enumerate(steps or range(120,120+count*4,4)):
        d=tmp_path/'frames'/f'sample-{100000+i*1000}-{i:06d}';d.mkdir(parents=True)
        c=dict(episode_id='a',physics_step=step,physics_dt_s=1/120,decimation=4,simulation_time_s=step/120)
        images={}
        for camera in ('front','left','right'):
            Image.new('RGB',(32,32),(i*30,10,50)).save(d/f'camera_{camera}.jpg')
            images['camera_'+camera]=dict(file=f'camera_{camera}.jpg',frame_id=f'a:{step}:{camera}',timestamp_unix_ms=100000+i*1000)
        (d/'sample.json').write_text(json.dumps(dict(simulation_clock=c,images=images)))
        samples.append(dict(timestamp_unix_ms=100000+i*1000,path=str(d.relative_to(tmp_path)),simulation_clock=c))
    return samples,dict(package_dir=str(tmp_path))


def test_native_vfr_pts_match_physics_and_duration_despite_slow_wall_clock(tmp_path):
    samples,ctx=episode(tmp_path)
    rows,fps=recordings._apply_video_skip(samples,ctx)
    assert len(rows)==4 and fps==30  # Endpoint stays in the data index, zero video interval.
    assert [r['video_pts_ms'] for r in rows]==pytest.approx([0,100/3,200/3,100])
    videos=recordings._make_recording_videos(str(tmp_path),rows,fps_override=fps)
    assert len(videos)==3
    for cam,meta in videos.items():
        assert meta['time_axis']=='simulation' and meta['placeholder_frames']==0
        assert meta['frame_sample_ms']==[100000,101000,102000,103000]
        with av.open(str(tmp_path/f'{cam}.mp4')) as container:
            stream=container.streams.video[0]
            assert float(stream.duration*stream.time_base)==pytest.approx(4/30,abs=1/90000)
            decoded=list(container.decode(video=0))
            assert len(decoded)==4
            assert [float(f.pts*f.time_base) for f in decoded]==pytest.approx([0,1/30,2/30,3/30],abs=1/90000)
            assert [int(f.to_ndarray(format='rgb24')[0,0,0]) for f in decoded]==pytest.approx([0,30,60,90],abs=5)
    assert recordings._video_alignment_report(videos,[])['ok']
    videos['front']['frame_presentation_ms'][1]+=5
    assert not recordings._video_alignment_report(videos,[])['ok']
    recordings._strip_encoded_camera_jpegs(str(tmp_path),videos)
    assert (tmp_path/samples[-1]['path']/'camera_front.jpg').exists()


def test_native_gaps_and_changed_epoch_are_explicit_and_not_filled(tmp_path):
    samples,ctx=episode(tmp_path,count=3,steps=[120,128,136])
    rows,_=recordings._apply_video_skip(samples,ctx)
    assert len(rows)==2
    assert ctx['native_exposure']['missing_samples_30fps']==2
    assert not ctx['native_exposure']['complete_30fps']
    assert ctx['native_exposure']['maximum_gap_ms']==pytest.approx(200/3)
    samples[-1]['simulation_clock']['episode_id']='old'
    annotated=native.annotate(samples,tmp_path)
    assert annotated[-1]['simulation_segment_excluded'] is True


def test_missing_native_pixels_cannot_fall_back_to_wall_or_duplicate_exposures(tmp_path):
    samples,ctx=episode(tmp_path)
    rows,fps=recordings._apply_video_skip(samples,ctx)
    (tmp_path/rows[1]['path']/'camera_front.jpg').unlink()
    with pytest.raises(RuntimeError,match='native simulation VFR encoding failed'):
        recordings._encode_one_camera_video(str(tmp_path),'front',rows,fps,100000,diagnostics={})


def test_native_standard_bag_camera_state_and_action_metadata_share_simulation_axis(tmp_path):
    import standard_bag
    samples,ctx=episode(tmp_path)
    native.plan(samples,ctx)
    samples=native.annotate(samples,tmp_path)
    messages,counts=standard_bag._collect_messages(str(tmp_path),samples,{})
    camera_topics={v[1] for v in standard_bag.CAMERA_SPECS}
    frames=[row for row in messages if row[0] in camera_topics]
    assert len(frames)==15
    assert sorted({standard_bag._ms_to_ns(row[1]) for row in frames})==[0,33333333,66666667,100000000,133333333]
    metadata=[json.loads(row[2]['data']) for row in messages if row[0]=='/cerebellum/native_exposure']
    assert [row['simulation_clock']['physics_step'] for row in metadata]==[120,124,128,132,136]
    assert metadata[0]['images']['camera_front']['timestamp_unix_ms']==100000
    project=native.event_time_mapper(tmp_path,samples)
    assert project(100000)==0 and project(101500)==pytest.approx(100/3)
