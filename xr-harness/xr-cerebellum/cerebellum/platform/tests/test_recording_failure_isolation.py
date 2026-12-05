import json
from pathlib import Path
from types import SimpleNamespace
import threading
import time

import av
import numpy as np
import pytest
import platform_recording as rec
from recording_cpu import CaptureBudget


def frame(camera,stamp=1000):
    return {'camera':camera,'timestamp_unix_ms':stamp,'timestamp_source':'receive_wallclock',
            'clock_id':'platform.receipt','frame_id':f'epoch:{camera}:{stamp}',
            'frame':av.VideoFrame.from_ndarray(np.zeros((12,16,3),dtype=np.uint8),format='rgb24'),
            'width':16,'height':12,'pts':123}


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    # Pairing tests inject frame timestamps and drain them without real cadence.
    monkeypatch.setattr(rec, "capture_budget", CaptureBudget(cpu_clock=lambda: 0))
    result=rec.PlatformRecorder('test','127.0.0.1:1',str(tmp_path))
    result.policy={**result.policy,'transport':'platform_shared'}
    result.whep=SimpleNamespace(whep_urls={'front':'shared','left':'shared','right':'shared'},stats=lambda:{})
    return result


def test_one_camera_write_failure_keeps_other_pixels_and_sample_index(recorder,monkeypatch):
    original=Path.write_bytes
    def write(path,data):
        if path.name=='camera_front.jpg': raise OSError('disk write failed')
        return original(path,data)
    monkeypatch.setattr(Path,'write_bytes',write)
    assert recorder._flush_whep_batch(0,[frame('front'),frame('left')])==1
    sample=next(recorder.samples_root.glob('*/sample.json'))
    meta=json.loads(sample.read_text())
    assert meta['images']['camera_front']['file'] is None
    assert 'disk write failed' in meta['images']['camera_front']['error']
    assert (sample.parent/meta['images']['camera_left']['file']).is_file()
    assert meta['images']['camera_left']['frame_id']=='epoch:left:1000'
    assert meta['missing_cameras']==['right']
    assert meta['alignment']['quality']=='unverified'
    assert meta['alignment']['camera_clock_ids']==['platform.receipt']
    assert recorder.metadata()['last_failure']['stage']=='camera_archive'
    # Later success must not erase the earlier failure record.
    monkeypatch.setattr(Path,'write_bytes',original)
    recorder._flush_whep_batch(1,[frame('front',2000)])
    assert 'disk write failed' in recorder.metadata()['last_failure']['error']
    assert 'disk write failed' in recorder.metadata()['last_error']


def test_failed_index_keeps_partial_files_and_does_not_reuse_sequence(recorder,monkeypatch):
    original=rec.os.replace
    monkeypatch.setattr(rec.os,'replace',lambda *args: (_ for _ in ()).throw(OSError('disk full')))
    assert recorder._flush_whep_batch(0,[frame('front')])==1
    partial=next(recorder.samples_root.iterdir())
    assert (partial/'camera_front.jpg').is_file()
    assert (partial/'sample.json.tmp').is_file()
    assert not (partial/'sample.json').exists()
    assert recorder.samples==0
    assert recorder.metadata()['last_failure']['stage']=='sample_archive'
    monkeypatch.setattr(rec.os,'replace',original)
    assert recorder._flush_whep_batch(1,[frame('front')])==2
    assert len(list(recorder.samples_root.iterdir()))==2
    assert (partial/'camera_front.jpg').is_file()
    assert recorder.samples==1


def test_bad_frame_has_explicit_reason_and_other_camera_survives(recorder):
    bad=frame('front');bad['frame']=None
    recorder._flush_whep_batch(0,[bad,frame('left')])
    meta=json.loads(next(recorder.samples_root.glob('*/sample.json')).read_text())
    assert 'jpeg_encoding_failed' in meta['images']['camera_front']['error']
    assert meta['images']['camera_left']['file']
    assert recorder.metadata()['whep_pixels']=={'written':1,'failed':1}


def test_sparse_pause_pairs_all_cameras_after_idle_between_keyframes(recorder, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(rec.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(recorder, "_poll_state", lambda: None)
    monkeypatch.setattr(recorder, "_await_initial_state", lambda: True)
    recorder._sparse_pause = True
    recorder._capture_paused = True
    frames = iter(frame(camera, 2000) for camera in ("front", "left", "right"))

    def take(_timeout):
        clock[0] += 3.0 if not clock[0] else .01
        item = next(frames, None)
        if item is None:
            recorder.stop_event.set()
        return item

    original = recorder._capture_committed

    def finish_after_group(meta):
        original(meta)
        recorder.stop_event.set()

    recorder.whep.take = take
    recorder.whep.ready = set(recorder.whep.whep_urls)
    monkeypatch.setattr(recorder, "_capture_committed", finish_after_group)
    recorder._run_whep()
    sample = json.loads(next(recorder.samples_root.glob("*/sample.json")).read_text())
    assert not sample["missing_cameras"]
    assert all(image["file"] for image in sample["images"].values())


def test_total_camera_stall_is_reported_once_and_worker_finishes(recorder,monkeypatch):
    clock=[0.]
    class Stream:
        ready=set()
        def take(self,timeout):
            clock[0]+=1
            if clock[0]>8: recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(rec.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    assert len(recorder.failures)==1
    assert recorder.failures[0]['stage']=='camera_stream'


def test_final_index_preserves_shared_frame_identity_clocks_and_partial_alignment(recorder):
    import recordings
    recorder._flush_whep_batch(0,[frame('front')])
    sample=next(recorder.samples_root.glob('*/sample.json'))
    entry=recordings._sample_frame_meta(str(sample.parent),1000)
    assert entry['front_frame_id']=='epoch:front:1000'
    assert entry['front_clock_id']=='platform.receipt'
    assert entry['alignment']['quality']=='unverified'
    assert entry['missing_cameras']==['left','right']
    assert 'front_md5' not in entry


def test_frozen_import_ignores_partial_and_late_samples(recorder, tmp_path):
    import recordings
    recorder._flush_whep_batch(0,[frame('front')])
    committed=next(recorder.samples_root.iterdir()).name
    partial=recorder.samples_root/'sample-2000-000001'
    partial.mkdir();(partial/'camera_front.jpg').write_bytes(b'partial')
    recorder._flush_whep_batch(2,[frame('left',3000)])
    package=tmp_path/'package';package.mkdir()
    ctx={'package_dir':str(package),'sample_root':str(recorder.samples_root),
         'started_ms':1000,'platform_recording':{'committed_samples':[committed]}}
    samples=recordings._copy_task_frames(ctx,4000)
    assert len(samples)==1
    assert [p.name for p in (package/'frames').iterdir()]==[committed]
    assert (partial/'camera_front.jpg').read_bytes()==b'partial'


def test_stop_timeout_reports_failure_with_stable_committed_inputs(recorder):
    recorder._flush_whep_batch(0,[frame('front')])
    recorder.whep.stop=lambda:None
    recorder.worker=SimpleNamespace(join=lambda timeout:None,is_alive=lambda:True)
    result=recorder.stop()
    assert result['worker_stopped'] is False
    assert result['sample_count']==len(result['committed_samples'])==1
    assert result['last_failure']['stage']=='worker_stop'
    recorder._flush_whep_batch(1,[frame('left',2000)])
    assert result['sample_count']==len(result['committed_samples'])==1


def test_faster_camera_does_not_overwrite_unpaired_shared_frame(recorder,monkeypatch):
    inputs = [frame('right',1000), frame('right',1033),
              frame('left',1035), frame('front',1036)]
    for index, item in enumerate(inputs):
        item['frame_id'] = f'epoch:sequence:{index}'
    clock=[0.]
    monkeypatch.setattr(rec.time,'monotonic',lambda:clock[0])
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:return inputs.pop(0)
            clock[0]+=.15
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    samples=[json.loads(p.read_text()) for p in sorted(recorder.samples_root.glob('*/sample.json'))]
    identities=[image['frame_id'] for s in samples for image in s['images'].values()]
    assert identities.count('epoch:sequence:0')==1
    assert identities.count('epoch:sequence:1')==1
    assert len(identities)==4
    assert [sample['timestamp_unix_ms'] for sample in samples]==[1000,1036]
    assert samples[0]['missing_cameras']==['front','left']
    assert samples[-1]['missing_cameras']==[]
    assert samples[-1]['alignment']['camera_span_ms']<=40


def test_arrival_receipts_preserve_source_metadata_without_changing_pairing(
        recorder, monkeypatch):
    inputs = [frame('right', 1000), frame('right', 1033),
              frame('left', 1035), frame('front', 1036)]
    for index, item in enumerate(inputs):
        item['frame_id'] = f'epoch:sequence:{index}'
    clock = [0.]
    monkeypatch.setattr(rec.time, 'monotonic', lambda: clock[0])

    class Stream:
        ready = {'front', 'left', 'right'}
        whep_urls = {name: 'shared' for name in ready}

        def take(self, timeout):
            if inputs:
                clock[0] += .01
                return inputs.pop(0)
            recorder.stop_event.set()
            return None

        def stop(self):
            pass

    recorder.whep = Stream()
    monkeypatch.setattr(recorder, '_poll_state', lambda: None)
    recorder._run_whep()
    result = recorder.finish()
    path = recorder.root / 'whep_receipts.jsonl'
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row['frame_id'] for row in rows] == [
        f'epoch:sequence:{index}' for index in range(4)]
    assert [row['timestamp_unix_ms'] for row in rows] == [1000, 1033, 1035, 1036]
    assert [row['received_mono_s'] for row in rows] == [.01, .02, .03, .04]
    assert all(row['clock_id'] == 'platform.receipt' for row in rows)
    assert result['whep_receipt_count'] == 4
    assert result['whep_receipt_file'] == 'whep_receipts.jsonl'


def test_source_prestart_frames_are_excluded_without_retimestamping_or_splitting_cohort(
        recorder, monkeypatch):
    recorder.started_ms = 1000
    inputs = [frame('front', 990), frame('right', 995), frame('left', 995),
              frame('right', 1005), frame('left', 1005), frame('front', 1006)]
    for index, item in enumerate(inputs):
        item['frame_id'] = f'epoch:sequence:{index}'
        item['timestamp_source'] = 'native_render_sensor_read_completed'
        item['clock_id'] = 'host:g:unix'
    clock = [0.]
    monkeypatch.setattr(rec.time, 'monotonic', lambda: clock[0])

    class Stream:
        ready = {'front', 'left', 'right'}
        whep_urls = {name: 'shared' for name in ready}

        def take(self, timeout):
            if inputs:
                clock[0] += .01
                return inputs.pop(0)
            recorder.stop_event.set()
            return None

    recorder.whep = Stream()
    monkeypatch.setattr(recorder, '_poll_state', lambda: None)
    recorder._run_whep()
    samples = [json.loads(p.read_text())
               for p in sorted(recorder.samples_root.glob('*/sample.json'))]
    assert len(samples) == 1
    assert samples[0]['timestamp_unix_ms'] == 1006
    assert samples[0]['missing_cameras'] == []
    assert {item['timestamp_unix_ms'] for item in samples[0]['images'].values()} == {1005, 1006}
    assert recorder._whep_source_pre_start_skipped == 3
    assert len(recorder._whep_receipts) == 6
    assert recorder.metadata()['source_pre_start_skipped'] == 3


def test_receipt_only_frames_keep_original_admission_boundary(recorder, monkeypatch):
    recorder.started_ms = 1000
    inputs = [frame('front', 990), frame('left', 1001), frame('right', 1002)]

    class Stream:
        ready = {'front', 'left', 'right'}
        whep_urls = {name: 'shared' for name in ready}

        def take(self, timeout):
            if inputs:
                return inputs.pop(0)
            recorder.stop_event.set()
            return None

    recorder.whep = Stream()
    monkeypatch.setattr(recorder, '_poll_state', lambda: None)
    recorder._run_whep()
    samples = [json.loads(p.read_text())
               for p in sorted(recorder.samples_root.glob('*/sample.json'))]
    assert any(item['timestamp_unix_ms'] == 990
               for sample in samples for item in sample['images'].values())
    assert recorder._whep_source_pre_start_skipped == 0


def test_receipt_sidecar_is_a_packaged_file_not_a_directory(recorder, tmp_path):
    recorder._flush_whep_batch(0, [frame('front')])
    recorder._whep_receipts = [{
        'camera': 'front', 'frame_id': 'epoch:front:1000',
        'timestamp_unix_ms': 1000, 'clock_id': 'platform.receipt',
        'received_mono_s': 1.25,
    }]
    (recorder.root / 'whep_receipts.jsonl').write_text(
        json.dumps(recorder._whep_receipts[0]) + '\n')
    package = tmp_path / 'package'
    package.mkdir()
    committed = next(recorder.samples_root.iterdir()).name
    ctx = {'package_dir': str(package), 'sample_root': str(recorder.samples_root),
           'started_ms': 1000, 'platform_recording': {
               'committed_samples': [committed],
               'whep_receipt_file': 'whep_receipts.jsonl'}}
    import recordings
    samples = recordings._copy_task_frames(ctx, 4000)
    assert len(samples) == 1
    target = package / 'whep_receipts.jsonl'
    assert target.is_file()
    assert json.loads(target.read_text())['received_mono_s'] == 1.25


def test_cross_generation_late_peers_keep_each_identity_once(recorder, monkeypatch):
    # Actual R49 order: two @0091 views arrive after the timeout, followed by
    # complete @0158 and @0224 generations. The old previous/current split
    # mixed @0158 with @0224, losing one identity and creating a false gap.
    inputs = [frame('right', 91), frame('front', 91), frame('left', 91),
              frame('front', 158), frame('left', 158), frame('right', 158),
              frame('front', 224), frame('left', 224), frame('right', 224)]
    for index, item in enumerate(inputs):
        item['frame_id'] = f'epoch:sequence:{index}'
        item['clock_id'] = 'sensor-clock'
        item['timestamp_source'] = 'sensor_header'
    clock = [0.]
    monkeypatch.setattr(rec.time, 'monotonic', lambda: clock[0])

    class Stream:
        ready = {'front', 'left', 'right'}
        whep_urls = {name: 'shared' for name in ready}

        def take(self, timeout):
            if inputs:
                clock[0] += .025
                return inputs.pop(0)
            recorder.stop_event.set()
            return None

    recorder.whep = Stream()
    monkeypatch.setattr(recorder, '_poll_state', lambda: None)
    recorder._run_whep()
    samples = _documents(recorder)
    identities = [image['frame_id'] for sample in samples
                  for image in sample['images'].values()]
    assert sorted(identities) == [f'epoch:sequence:{index}' for index in range(9)]
    for sample in samples:
        stamps = [image['timestamp_unix_ms'] for image in sample['images'].values()]
        assert max(stamps) - min(stamps) <= 40
    assert not any(sample['camera_pairing_gaps'] for sample in samples)


def test_cohort_merge_does_not_compare_different_clock_domains(recorder):
    inputs = [frame('front', 1000), frame('left', 1000), frame('right', 1001)]
    inputs[1]['clock_id'] = 'other-clock'
    for index, item in enumerate(inputs):
        item['frame_id'] = f'epoch:sequence:{index}'

    class Stream:
        ready = {'front', 'left', 'right'}
        whep_urls = {name: 'shared' for name in ready}

        def take(self, timeout):
            if inputs:
                return inputs.pop(0)
            recorder.stop_event.set()
            return None

    recorder.whep = Stream()
    recorder._run_whep()
    samples = _documents(recorder)
    identities = [image['frame_id'] for sample in samples
                  for image in sample['images'].values()]
    assert sorted(identities) == [f'epoch:sequence:{index}' for index in range(3)]
    for sample in samples:
        stamps = [image['timestamp_unix_ms'] for image in sample['images'].values()
                  if image['clock_id'] == 'platform.receipt']
        if len(stamps) > 1:
            assert max(stamps) - min(stamps) <= 40


def test_same_stamp_arrival_jitter_does_not_split_complementary_camera_cohorts(recorder,monkeypatch):
    inputs=[frame('front',1000),frame('left',1000),frame('right',1000),
            frame('front',1067),frame('left',1067),frame('right',1067)]
    clock=[0.]
    monkeypatch.setattr(rec.time,'monotonic',lambda:clock[0])
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:
                clock[0]+=.019
                return inputs.pop(0)
            clock[0]+=.05
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    samples=_documents(recorder)
    assert len(samples)==2, samples
    assert all(sample['missing_cameras']==[] for sample in samples)
    assert all(sample['alignment']['camera_span_ms']==0 for sample in samples)


def test_late_matching_stamp_can_complete_pending_partial_cohort(recorder,monkeypatch):
    inputs=[frame('front',1000),frame('front',1067),
            frame('left',1000),frame('right',1000),
            frame('left',1067),frame('right',1067)]
    for index, item in enumerate(inputs):
        item['frame_id'] = f'epoch:sequence:{index}'
    clock=[0.]
    monkeypatch.setattr(rec.time,'monotonic',lambda:clock[0])
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:
                clock[0]+=.025
                return inputs.pop(0)
            if not recorder.stop_event.is_set():
                recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    samples=_documents(recorder)
    assert all(sample['missing_cameras']==[] for sample in samples), [(s['sequence'], s['timestamp_unix_ms'],s['missing_cameras'], {name:item['frame_id'] for name,item in s['images'].items()}) for s in samples]
    assert [sample['alignment']['camera_span_ms'] for sample in samples]==[0,0]


def test_replaced_cohort_without_peer_retires_at_bounded_deadline(recorder,monkeypatch):
    inputs=[frame('front',1000),frame('front',1067)]
    for index, item in enumerate(inputs):
        item['frame_id'] = f'epoch:sequence:{index}'
    clock=[0.]
    monkeypatch.setattr(rec.time,'monotonic',lambda:clock[0])
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:
                clock[0]+=.025
                return inputs.pop(0)
            clock[0]+=.13
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    samples=_documents(recorder)
    assert [sample['timestamp_unix_ms'] for sample in samples]==[1000,1067]
    assert all(sample['missing_cameras']==['left','right'] for sample in samples)


def test_stop_drain_pairs_compatible_current_and_replaced_cohorts(recorder,monkeypatch):
    inputs=[frame('right',1000),frame('right',1033),frame('left',1035)]
    for index, item in enumerate(inputs):
        item['frame_id'] = f'epoch:sequence:{index}'
    clock=[0.]
    monkeypatch.setattr(rec.time,'monotonic',lambda:clock[0])
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:return inputs.pop(0)
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    samples=_documents(recorder)
    identities=[image['frame_id'] for sample in samples for image in sample['images'].values()]
    assert sorted(identities)==[f'epoch:sequence:{index}' for index in range(3)]
    assert any(set(sample['images'])=={'camera_left','camera_right'} for sample in samples)
    for sample in samples:
        stamps=[image['timestamp_unix_ms'] for image in sample['images'].values()]
        assert max(stamps)-min(stamps)<=40


def test_replaced_cohort_complete_names_still_reports_source_skew(recorder,monkeypatch):
    inputs=[frame('front',1000),frame('front',1067),
            frame('left',1000),frame('right',1067)]
    for item in inputs:
        item.update(clock_id='sensor-clock',timestamp_source='sensor_header')
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:return inputs.pop(0)
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    samples=_documents(recorder)
    assert len(samples)==2
    assert [sample['timestamp_unix_ms'] for sample in samples]==[1000,1067]
    assert [set(sample['images']) for sample in samples]==[
        {'camera_front','camera_left'}, {'camera_front','camera_right'}]
    for sample in samples:
        stamps=[image['timestamp_unix_ms'] for image in sample['images'].values()]
        assert max(stamps)-min(stamps)<=40
        assert sample['camera_pairing_gaps']==[]


def test_complete_current_does_not_split_late_previous_single_camera(recorder,monkeypatch):
    # Live R40 emitted front-only then left+right for the same source stamp.
    inputs=[frame('front',1000),frame('front',1067),
            frame('left',1000),frame('left',1067),frame('right',1000),frame('right',1067)]
    for index,item in enumerate(inputs):
        item['frame_id']=f'epoch:sequence:{index}'
    clock=[0.]
    monkeypatch.setattr(rec.time,'monotonic',lambda:clock[0])
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:
                clock[0]+=.025
                return inputs.pop(0)
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    samples=_documents(recorder)
    assert [sample['timestamp_unix_ms'] for sample in samples]==[1000,1067]
    assert all(sample['missing_cameras']==[] for sample in samples), [(sample['timestamp_unix_ms'],sample['missing_cameras'],{name:item['frame_id'] for name,item in sample['images'].items()}) for sample in samples]


def test_late_previous_single_camera_after_two_newer_peers(recorder,monkeypatch):
    inputs=[frame('front',1000),frame('front',1067),
            frame('left',1000),frame('left',1067),frame('right',1000),frame('right',1067)]
    for index,item in enumerate(inputs):
        item['frame_id']=f'epoch:sequence:{index}'
    clock=[0.]
    monkeypatch.setattr(rec.time,'monotonic',lambda:clock[0])
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:
                clock[0]+=.025
                return inputs.pop(0)
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    samples=_documents(recorder)
    assert [sample['timestamp_unix_ms'] for sample in samples]==[1000,1067]
    assert all(sample['missing_cameras']==[] for sample in samples)
    identities=[image['frame_id'] for sample in samples for image in sample['images'].values()]
    assert sorted(identities)==[f'epoch:sequence:{index}' for index in range(6)]


def _documents(recorder):
    return [json.loads(path.read_text())
            for path in sorted(recorder.samples_root.glob('*/sample.json'))]


def test_out_of_phase_arrivals_keep_freshest_coherent_set_and_real_gaps(recorder,monkeypatch):
    # The left camera missed the previous sampling period. Pairing all three
    # slots would create an 85ms stale-left sample (the R25 live failure).
    inputs=[frame('left',1000),frame('right',1084),frame('front',1085),
            frame('left',1135),frame('right',1136)]
    for item in inputs:
        item.update(clock_id='sensor-clock',timestamp_source='sensor_header')
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:return inputs.pop(0)
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    samples=_documents(recorder)
    assert [{name.removeprefix('camera_'):image['timestamp_unix_ms']
             for name,image in sample['images'].items()} for sample in samples]==[
        {'front':1085,'right':1084}, {'left':1135,'right':1136}]
    assert samples[0]['missing_cameras']==['left']
    assert samples[0]['camera_pairing_gaps']==[
        {'camera':'left','reason':'source_clock_skew_exceeded',
         'timestamp_unix_ms':1000,'threshold_ms':40,'span_ms':85}]
    for sample in samples:
        stamps=[image['timestamp_unix_ms'] for image in sample['images'].values()]
        assert max(stamps)-min(stamps)<=40
        for image in sample['images'].values():
            assert image['timestamp_source']=='sensor_header'
            assert image['clock_id']=='sensor-clock'


def test_over_span_timeout_keeps_coherent_pair_and_receipt_gap(recorder,monkeypatch):
    inputs=[frame('left',70),frame('front',1000),frame('right',1001)]
    clock=[0.]
    monkeypatch.setattr(rec.time,'monotonic',lambda:clock[0])
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:return inputs.pop(0)
            clock[0]+=.15
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    monkeypatch.setattr(recorder,'_poll_state',lambda:None)
    recorder._run_whep()
    samples=_documents(recorder)
    stale_pair=next(sample for sample in samples if 'camera_front' in sample['images'])
    assert stale_pair['images'].keys()=={'camera_front','camera_right'}
    assert stale_pair['missing_cameras']==['left']
    assert stale_pair['camera_pairing_gaps'][0]['timestamp_unix_ms']==70
    assert stale_pair['camera_pairing_gaps'][0]['reason']=='receipt_clock_skew_exceeded'
    assert stale_pair['alignment']['camera_clock_ids']==['platform.receipt']


def test_slow_first_state_binding_finishes_before_first_batch_commit(recorder,monkeypatch):
    from cerebellum_robot.motion_pb2 import RobotState
    entered=threading.Event()
    release=threading.Event()
    bound=threading.Event()
    failures=[]
    def delayed_state():
        if entered.is_set():
            return RobotState(timestamp_unix_ms=1000,backend='test')
        entered.set()
        if not release.wait(2):
            failures.append('timed out waiting to complete delayed state read')
        return RobotState(timestamp_unix_ms=1000,backend='test')
    monkeypatch.setattr(recorder,'_read_state',delayed_state)
    class Transport:
        def arm_targets(self,timeout):
            bound.set()
            return []
        def _tx_targets(self,targets): return []
    monkeypatch.setattr(rec.motion_client,'stub_raw',lambda address:Transport())
    recorder._shared_service=SimpleNamespace(ensure=lambda *args:object())
    inputs=[frame('front',1000),frame('left',1001),frame('right',1002)]
    clock=[0.]
    monkeypatch.setattr(rec.time,'monotonic',lambda:clock[0])
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if not bound.is_set():
                release.set()
                if recorder._state_binding is None:
                    failures.append('camera consumed before state binding ready')
            if inputs:return inputs.pop(0)
            clock[0]+=.15  # flush the final pending batch without a sleep
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    paired=[]
    def pair(cameras,state):
        if recorder._state_binding is None or state is None:
            failures.append('batch committed without initial state binding')
        paired.append(cameras)
        return state,[],{'quality':'test' if state is not None else 'unavailable'},[]
    monkeypatch.setattr(recorder,'_paired_state',pair)
    worker=threading.Thread(target=recorder._run_whep)
    worker.start()
    assert entered.wait(2)
    release.set()
    worker.join(3)
    assert not worker.is_alive()
    assert failures==[]
    assert entered.is_set() and paired
    sample=_documents(recorder)[0]
    assert sample['state']['backend']=='test'
    assert sample['alignment']['quality']=='test'


def test_initial_subscription_failure_is_explicit_and_retried_without_fabrication(recorder,monkeypatch):
    attempts=[]
    def unavailable():
        attempts.append(1)
        raise RuntimeError('subscription offline')
    monkeypatch.setattr(recorder,'_read_state',unavailable)
    recorder._shared_service=SimpleNamespace(ensure=lambda *args:object())
    inputs=[frame('front',1000)]
    class Stream:
        ready={'front','left','right'}
        whep_urls={name:'shared' for name in ready}
        def take(self,timeout):
            if inputs:return inputs.pop(0)
            recorder.stop_event.set()
            return None
    recorder.whep=Stream()
    recorder._run_whep()
    sample=_documents(recorder)[0]
    assert sample['state'] is None
    assert sample['state_samples']==[]
    assert sample['alignment']['quality']=='unavailable'
    assert sample['alignment']['reason']=='state_subscription_not_ready'
    assert len(attempts)==1
    assert any(event['stage']=='state_subscription' for event in recorder.failures)


def test_late_slow_read_cannot_pair_pretask_frame_or_hide_clock_identity(recorder,monkeypatch):
    # Out-of-order receipt must not turn an old source timestamp into a current
    # one; its unpaired frame remains an explicit gap, not a fabricated stamp.
    old=frame('left',70)
    fresh=[frame('front',1000),frame('right',1001)]
    pending={item['camera']:item for item in [old,*fresh]}
    gaps=[]
    picked=recorder._coherent_whep_batch(pending,set(pending),gaps=gaps)
    assert [item['timestamp_unix_ms'] for item in picked]==[1000,1001]
    assert gaps==[{'camera':'left','reason':'receipt_clock_skew_exceeded',
                  'timestamp_unix_ms':70,'threshold_ms':40,'span_ms':931}]
    recorder._flush_whep_batch(0,picked,gaps=gaps)
    sample=_documents(recorder)[0]
    assert sample['images'].keys()=={'camera_front','camera_right'}
    assert sample['timestamp_unix_ms']==1001
    assert sample['missing_cameras']==['left']
    assert sample['camera_pairing_gaps']==gaps


def test_archive_waits_out_transient_conversion_budget_and_keeps_pixels(recorder, tmp_path):
    """Reproduce the run-1ce70612db86 burst: two consumers hold both device slots.

    The archive request must wait for a bounded slot instead of immediately
    recording `conversion_capacity`; once the burst ends all three camera JPEGs
    and the sample index are written. This exercises the real shared Service /
    ConversionBudget path, not a fake that turns the error into success.
    """
    import io
    import time
    from concurrent.futures import ThreadPoolExecutor
    from PIL import Image
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    from observations.budget import ConversionBudget
    from observations.service import Service
    from observations.store import SourceKey

    address = recorder.address
    service = Service(
        allowed=lambda: [address],
        conversion_budget=ConversionBudget(total_bytes=1 << 20,
                                           device_bytes=1 << 20,
                                           slots=4, device_slots=2),
        conversion_wait_s=2.0,
    )
    recorder._shared_service = service
    infos = {}
    try:
        for index, (camera, color) in enumerate(
                (("front", (220, 20, 20)), ("left", (20, 220, 20)), ("right", (20, 20, 220)))):
            key = SourceKey(address, "camera." + camera, "rgb")
            epoch = service.store.begin(key)
            output = io.BytesIO()
            Image.new("RGB", (24, 16), color).save(output, format="PNG")
            stamp = 1000 + index
            payload = pb.Sample(data=output.getvalue(), encoding="png").SerializeToString()
            sample = service.store.publish(
                key, epoch, payload, timestamp_ns=stamp * 1_000_000,
                clock_id="platform.receipt", timestamp_source="receive_wallclock",
                size=len(payload))
            infos[camera] = {
                "camera": camera, "timestamp_unix_ms": stamp,
                "timestamp_source": "receive_wallclock", "clock_id": "platform.receipt",
                "frame_id": sample.identity, "pts": None, "width": 24, "height": 16,
                "_sample": sample,
            }

        release = threading.Event()
        both_entered = threading.Event()
        entered = []
        entered_lock = threading.Lock()

        class Slow:
            width = height = 8

            def to_ndarray(self, format):
                with entered_lock:
                    entered.append(1)
                    if len(entered) == 2:
                        both_entered.set()
                release.wait(3)
                return np.zeros((8, 8, 3), dtype=np.uint8)

        occupants = []
        for index in range(2):
            key = SourceKey(address, "slow." + str(index), "rgb")
            epoch = service.store.begin(key)
            occupants.append(service.store.publish(
                key, epoch, {"frame": Slow()}, timestamp_ns=9000 * 1_000_000, size=100))

        with ThreadPoolExecutor(2) as owners:
            owner_jobs = [owners.submit(service.sample_rgb, sample) for sample in occupants]
            assert both_entered.wait(2)
            with ThreadPoolExecutor(1) as archive:
                archived = archive.submit(recorder._flush_whep_batch, 0,
                                          list(infos.values()))
                time.sleep(.2)
                assert not archived.done(), "archive should wait for a slot, not fail immediately"
                release.set()
                assert archived.result(5) == 1
            for job in owner_jobs:
                job.result(3)

        assert recorder.failures == []
        assert recorder.metadata()["whep_pixels"] == {"written": 3, "failed": 0}
        sample_json = next(recorder.samples_root.glob("*/sample.json"))
        document = json.loads(sample_json.read_text())
        for camera in ("front", "left", "right"):
            entry = document["images"]["camera_" + camera]
            assert entry["file"] == "camera_" + camera + ".jpg"
            assert (sample_json.parent / entry["file"]).is_file()
    finally:
        release.set()
        service.close()


def test_poll_state_reads_every_period_not_half_rate(recorder, monkeypatch):
    """Skeptic defect: a doubled wait() halved the shared-state polling rate.

    After the first attempt the loop must still perform one read per period,
    not wait twice between reads. Two consecutive reads must complete within
    roughly two periods, not four.
    """
    from cerebellum_robot.motion_pb2 import RobotState
    reads = []

    def read():
        reads.append(rec.time.monotonic())
        if len(reads) >= 3:
            recorder.stop_event.set()
        return RobotState(timestamp_unix_ms=1000, backend='test')

    monkeypatch.setattr(recorder, '_read_state', read)
    monkeypatch.setattr(recorder, '_read_state_binding', lambda: True)
    recorder._shared_service = SimpleNamespace(ensure=lambda *a: object())
    recorder.sample_hz = 20.0  # period 50ms
    worker = threading.Thread(target=recorder._poll_state, daemon=True)
    worker.start()
    worker.join(5)
    recorder.stop_event.set()
    assert not worker.is_alive(), "poller did not stop after 3 reads"
    assert len(reads) >= 3
    # With one wait per iteration the 2nd and 3rd reads are ~period apart;
    # the halved-rate bug would put ~2*period between them.
    gap = reads[2] - reads[1]
    assert gap < 0.12, f"polling cadence regressed: consecutive read gap {gap:.3f}s"


def test_initial_state_backend_error_text_is_preserved(recorder, monkeypatch):
    """Skeptic defect: application-level GetState error lost the real text.

    A GetState response carrying error='state backend unavailable' must record
    that exact string, not collapse to a generic subscription message.
    """
    from cerebellum_robot.motion_pb2 import RobotState
    attempts = []

    def read():
        attempts.append(1)
        recorder.stop_event.set()  # stop after the first real attempt
        return RobotState(timestamp_unix_ms=1000, backend='test',
                          error='state backend unavailable')

    monkeypatch.setattr(recorder, '_read_state', read)
    recorder._shared_service = SimpleNamespace(ensure=lambda *a: object())
    worker = threading.Thread(target=recorder._poll_state, daemon=True)
    worker.start()
    worker.join(5)
    recorder.stop_event.set()
    assert not worker.is_alive()
    assert attempts, "poller never attempted a read"
    assert any('state backend unavailable' in str(event.get('error', ''))
               for event in recorder.failures), recorder.failures
