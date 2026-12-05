"""Offline source-event observation probe; no robot-control path.

Requires the official watcher-bench reader and configured model endpoint.
Results are diagnostic examples, never a benchmark adoption claim by themselves.
"""
import base64
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT/'cerebellum/tools'),str(ROOT/'cerebellum/tools/acceptance'),str(ROOT/'cerebellum/platform'),'/tmp/cerebellum-watcher-bench-v2/src']
import watcher
from bench_watcher_runner import LockedRelease, prior_query_index
from xr_causal_observe import prior_observations,snapshot
from data_sources.settings_store import _settings_snapshot
from tests.test_judge_states import _bare_watcher
import monitor_frames
from physical_event_contract import source_bound_event, dedupe_source_events

RELEASE=Path(os.environ.get('WATCHER_RELEASE','/tmp/watcher-bench-data/releases/watcher-v2'))
POINT=os.environ.get('POINT_ID','p186bf6ab5a30')


def main():
    settings=_settings_snapshot()
    tasks={}
    with (RELEASE/'tasks.jsonl').open() as input_file:
        for line in input_file:
            row=json.loads(line);tasks[row['id']]=row
    current_row=tasks[POINT]
    family=prior_query_index(RELEASE,tasks)[current_row['zip']]
    current_point=family[POINT]
    ordered=prior_observations(family,POINT,goal_mode=current_point['mode'])
    chosen=(ordered[:1]+ordered[-1:]) if ordered else []
    source_public=[family[x['id']] for x in chosen]
    assert all(x['t']<current_point['t'] for x in source_public)
    with LockedRelease(RELEASE) as release:
        old_frames=[]
        for point in source_public:
            view=snapshot(release,{**tasks[point['id']],'t':point['t'],'mode':point.get('mode'),'seg':point.get('seg')},role='earlier_source')
            view['time_origin']='relative_playback'
            view['ts']=point['t']
            old_frames.append(view)
        joined_current={**current_row,'t':current_point['t'],'mode':current_point.get('mode'),'seg':current_point.get('seg')}
        current=snapshot(release,joined_current,role='current')
        current['ts']=float(current_point['t'])
        current['timestamp_caption']='Source relative playback query cutoff '+str(current['ts'])+'; no shared camera wall clock claimed'
        current['time_origin']='relative_playback'
        current['state']={'archived':True}
        current['state_samples']=[]
        current['alignment_quality']='archive_only'
        current['robot_state_text']=json.dumps({'archived_only':True,'last_release_not_current':current_row.get('telemetry')},ensure_ascii=False)
        initial={
            'ts':0.0,
            'front_frame_id':current_row['frames']['initial'],
            'observation_id':'original-instruction-start-'+POINT,
            'front':base64.b64encode(release.frame(POINT,'initial')).decode('ascii'),
            'timestamp_caption':'ORIGINAL instruction start reference; all subsequent action mechanism unproven by this picture'
        }
    previous=old_frames[-1] if old_frames else None
    if not old_frames:
        _no_source={'point_id':POINT,'source_instruction':current_row['instruction'],'past_source':[],
            'comparison_mode':'no_prior_source_history','physical_facts':[],'rejected_event_observations':[]}
        _empty_path=Path(os.environ.get('EVIDENCE_OUT','/tmp/cup-actual-source-evidence'))
        _empty_path.mkdir(parents=True,exist_ok=True)
        (_empty_path/'current_judge_vs_source_event.json').write_text(json.dumps(_no_source,ensure_ascii=False,indent=2))
        print(json.dumps(_no_source,ensure_ascii=False,indent=2))
        raise SystemExit(0)
    observation=monitor_frames.observation(old_frames,layout='grid',details=4)
    parts=[{'type':'image_url','image_url':{'url':'data:image/jpeg;base64,'+image}} for image in observation['images']]
    query=(
        'Record only directly visible physical changes from this old-to-new camera sequence. '
        'Report whether the named object moved with the gripper off its original support; '
        'then whether it later was observed resting on a concrete support and separated from the gripper. '
        'A closing gripper, mere approach, disappearance, or a flat final-looking pose is NOT proof of a place. '
        'Never invent prior movements or speculate on task completion. '
        'Return a JSON {"events":[{"type":"grasp|carry|place|drop","object":"the identified object","destination":"visible supporting surface","time":0.0,"before_frame_id":"source-before","frame_id":"source-after","evidence":"direct"}]}. '
        'Every frame identifier and time must be strictly from the supplied source list; uncertainty must be reported by omitting that record. '
        'The task instruction is only for object identification: '+current_row['instruction']+'\n'
        'Allowed source metadata: '+json.dumps([
            {'front_frame_id':f['front_frame_id'],'right_frame_id':f['right_frame_id'],
             'left_frame_id':f['left_frame_id'],'t':f['ts']}
            for f in old_frames
        ])
    )
    parts.append({'type':'text','text':query})
    _observation_parent=Path(os.environ.get('EVIDENCE_OUT','/tmp/cup-actual-source-evidence'))
    _observation_parent.mkdir(parents=True,exist_ok=True)
    _parcel=_observation_parent/('observer_response_'+POINT+'.json')
    _same_source=False
    if _parcel.exists() and not os.environ.get('REFRESH_OBSERVER'):
        _prior=json.loads(_parcel.read_text())
        _actual_sources=[(p['id'],p['t']) for p in source_public]
        _actual_permitted=[{'id':f['front_frame_id'],'left':f['left_frame_id'],
                              'right':f['right_frame_id'],'time':f['ts']} for f in old_frames]
        _same_source=(
            _prior.get('source_intervals') == [list(x) for x in _actual_sources]
            and _prior.get('permitted_sources') == _actual_permitted
            and _prior.get('point_id') == POINT
            and _prior.get('original_instruction') == current_row['instruction']
            and _prior.get('time_origin') == 'relative_playback'
        )
        if not _same_source:
            # Keep stale output but never use it for this exact goal/three-camera query.
            _prior=None
    if _same_source:
        _prior=json.loads(_parcel.read_text())
        response=_prior['raw']
        observation_seconds=_prior.get('infer_s')
    else:
        result_text,observation_seconds,finish=watcher.core.k3_call(
            settings['vlm_base_url'],settings['vlm_model'],settings['vlm_api_key'],parts,thinking=False,timeout=90)
        response=watcher.core.parse_json(result_text)
    _parcel.write_text(json.dumps({
        'point_id':POINT,'original_instruction':current_row['instruction'],
        'raw':response,'infer_s':observation_seconds,
        'source_intervals':[(p['id'],p['t']) for p in source_public],
        'permitted_sources':[
            {'id':frame['front_frame_id'],
             'left':frame['left_frame_id'],'right':frame['right_frame_id'],
             'time':frame['ts']}
            for frame in old_frames
        ],
        'time_origin':'relative_playback'
    },ensure_ascii=False,indent=2),encoding='utf-8')
    case_id='same-physical-case-'+POINT
    frame_records=[
        {'frame_id':frame[camera+'_frame_id'],'at':frame['ts'],'camera':camera}
        for frame in old_frames for camera in ('front','left','right')
    ]
    if any(frame.get('time_origin')!='relative_playback' for frame in old_frames):
        raise ValueError('do not present unlabelled relative cohort time as physical wall clock')
    accepted=[]
    rejected=[]
    for item in response.get('events',[]) if isinstance(response,dict) else []:
        try:
            # Frame index/camera are from the actually loaded trio, not model prose.
            # Stage owner/instruction are the current query, not imagined future progress.
            evidence=source_bound_event(item,frame_records,cutoff=float(current['ts']),
                task_id=case_id,goal_id=current_row['instruction'],correction_epoch=0)
            accepted.append(evidence)
        except (ValueError,TypeError) as exc:
            rejected.append(str(exc))
    accepted=dedupe_source_events(accepted)

    save_dir=_observation_parent
    save_dir.mkdir(parents=True,exist_ok=True)
    path=save_dir/(POINT+'_event_inbox.jsonl')
    if accepted:
        payload={
            'event':'progress','tier':'mid','in_reply_to':case_id,
            'observed_at':max(p['t'] for p in source_public),
            'observed_from':min(p['t'] for p in source_public),
            'summary':json.dumps({'events':accepted},ensure_ascii=False),
            'evidence_refs':[{'kind':'real_before_after_frames','ids':[e['previous_frame'],e['frame']]} for e in accepted],
            'kind':'physical_event_recording_no_goal_verdict',
            'correction_epoch':0,'mid_seq':1,
            'goal_id':current_row['instruction'],
            'period':{'start':min(p['t'] for p in source_public),'end':max(p['t'] for p in source_public),
                      'time_origin':'relative_playback'}
        }
        path.write_text(json.dumps(payload,ensure_ascii=False)+chr(10),encoding='utf-8')


    def run(with_direct):
        w=_bare_watcher(None)
        w.args.task_id=case_id
        w.args.instruction=current_row['instruction']
        w.args.judge_frame_dir=''
        w.args.vlm_base_url=settings['vlm_base_url']
        w.args.vlm_model=settings['vlm_model']
        w.args.vlm_api_key=settings['vlm_api_key']
        w._judged_text=lambda:current_row['instruction']
        w.args.judge_initial_frame='instruction'
        w._initial_snapshot=initial
        w._monitor_inbox=None
        if with_direct and accepted:
            w._monitor_inbox=str(path)
        passed_scope=w._monitor_evidence(10,step_id=None,correction_episode=None,cutoff=current['ts'],goal_id=None) if w._monitor_inbox else None
        with patch.object(watcher,'_fetch_robot_state',side_effect=AssertionError('offline replay is read-only')):
            verdict=w._judge_one(1,current,current['ts'],initial_snapshot=initial,target_instruction=current_row['instruction'],prev_snapshot=previous)
        return {'event_enabled':bool(with_direct and accepted),
                'comparison_mode':('prior_vs_direct_source_evidence' if accepted else 'repeat_no_new_physical_evidence'),
                'scope_text':passed_scope,'judgement':verdict}

    replies=[run(False),run(True)]
    output={
        'source_instruction':current_row['instruction'],
        'past_source':[(p['id'],p['t']) for p in source_public],
        'physical_facts':accepted,
        'rejected_event_observations':rejected,
        'observer_latency':observation_seconds,
        'replies':replies
    }
    (save_dir/'current_judge_vs_source_event.json').write_text(
        json.dumps(output,ensure_ascii=False,indent=2),encoding='utf-8')
    if path.exists() and not accepted:
        path.unlink()
    print(json.dumps(output,ensure_ascii=False,indent=2))


if __name__ == "__main__":
    main()
