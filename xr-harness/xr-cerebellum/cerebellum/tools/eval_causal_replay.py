#!/usr/bin/env python3
"""Offline causal-replay experiment. Read-only VLM calls; no robot RPC.

Only original instruction, image references and telemetry tags from the public
release are fed to model. The scorer-only query-time index is used to limit
observation availability, never as class truth. Future frames are never used.
"""
from __future__ import annotations
import argparse
import base64
from pathlib import Path
import os
import json
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parent / "acceptance"))

REPO = Path(__file__).resolve().parents[2]
DEFAULT = Path('/tmp/watcher-bench-data/releases/watcher-v2')


def build_case(args):
    sys.path[:0] = [str(REPO / "cerebellum/platform"), str(REPO / "cerebellum/tools"), args.bench_python]
    import watcher
    from tests.test_judge_states import _bare_watcher
    import monitor_frames
    from bench_watcher_runner import LockedRelease, prior_query_index
    from xr_causal_observe import prior_observations, snapshot
    from data_sources.settings_store import _settings_snapshot

    source = Path(args.release)
    with (source / "points.json").open(encoding="utf-8") as stream:
        keys = json.load(stream)
    tasks = {r["id"]: r for r in map(json.loads, (source / "tasks.jsonl").open())}
    points_by_id = {r["id"]: r for r in keys["points"]}
    assert args.point_id in tasks and args.point_id in points_by_id
    current = points_by_id[args.point_id]
    row = tasks[args.point_id]
    here = current["t"]
    family = prior_query_index(source, tasks)[row["zip"]]
    before = prior_observations(family, args.point_id, goal_mode=args.goal)
    prior_rows = [family[x["id"]] for x in before[-args.history_limit:]]
    selection = prior_rows + [current]
    assert not row or selection[-1]["t"] == here  # current is included as viewpoint, not future
    settings = _settings_snapshot()
    with LockedRelease(source) as release:
        frames = [snapshot(
            release, {**tasks[p['id']], 't': p['t'], 'mode': p['mode'], 'seg': p.get('seg')},
            role='previous') for p in selection]
        initial = {"front": release.frame(args.point_id, "initial")}
        # Current sample carries source-relative t. Absence of a raw camera clock is
        # made explicit; it cannot be silently overwritten by front's view time.
        obs = monitor_frames.observation(frames, details=2) if len(frames) > 1 else None
        if obs is not None:
            content = [{"type":"image_url", "image_url":{"url":"data:image/jpeg;base64," + x}} for x in obs['images']]
            body = monitor_frames.narration_body(
                obs['kind'], obs.get('details'),
                frames[-1]['ts'] - frames[0]['ts'], row['instruction'], frames,
                facts='若缺少绝对曝光时间或绝对机械触觉报告，明确说明相对回放阶段；没有从观望预设结果。')
            from memory_lane import k3_call
            text, infer_s, finish = k3_call(
                settings['monitor_vlm_base_url'], settings['monitor_vlm_model'],
                settings['monitor_vlm_api_key'], content + [{"type":"text","text":body}],
                thinking=False, timeout=90)
            if args.save_dir:
                out = Path(args.save_dir); out.mkdir(parents=True, exist_ok=True)
                for i, image in enumerate(obs['images']):
                    (out / f'{i}.jpg').write_bytes(__import__('base64').b64decode(image))
        else:
            text, infer_s, finish = None, 0.0, 'no_prior'

        current_snap = snapshot(
            release, {**row, 't': here, 'mode': current['mode'], 'seg': current.get('seg')},
            role='current query point')
        initial['front'] = base64.b64encode(initial['front']).decode('ascii')
        initial['front_frame_id'] = row['frames']['initial']
        initial['timestamp_caption'] = 'recorded query instruction start, non-current reference'
        initial['observation_id'] = 'instruction-start-' + args.point_id
        current_snap['state'] = {'archived': True}
        current_snap['state_samples'] = []
        current_snap['alignment_quality'] = 'archive_only'
    current_snap['robot_state_text'] = json.dumps({
        'archived_only': True, 'telemetry': row.get('telemetry') or None,
        'replay_frame_period': 'current query pose; historical releases are not current physical state',
    }, ensure_ascii=False)
    sample_period = obs['period'] if obs is not None else None
    previous = frames[-2] if len(frames) > 1 else None
    return (args, row, current_snap, initial, settings, text,
            sample_period, infer_s, previous)


def judge_from(case, use_monitor=False, out_dir=None, use_previous=False):
    import watcher
    from tests.test_judge_states import _bare_watcher
    args, row, snap, initial, settings, narration, period, infer_s, previous = case
    args.watch_dir = None
    w = _bare_watcher(None)
    w.args.task_id = 'causal-' + row['id']
    w.args.vlm_base_url = settings['vlm_base_url']
    w.args.vlm_model = settings['vlm_model']
    w.args.vlm_api_key = settings['vlm_api_key']
    w.args.instruction = row['instruction']
    w.args.judge_frame_dir = ''
    w._judged_text = lambda: row['instruction']
    w._initial_snapshot = initial
    w.args.judge_initial_frame = 'instruction'
    w._monitor_inbox = None
    if use_monitor and narration:
        if out_dir is None:
            out_dir = tempfile.mkdtemp(prefix='causal-watcher-inbox-')
        payload = {'event':'progress', 'tier':'mid', 'in_reply_to':w.args.task_id,
                   'observed_from':period['observed_from'],
                   'observed_at':period['observed_at'], 'mid_seq':1,
                   'target_step':period.get('target_step') if isinstance(period,dict) else None,
                   'decision_mode':'bounded_contact_only',
                   'window_id':'causal-prior' , 'summary': narration,
                   'kind':'narrative_and_structured_observation'}
        path = Path(out_dir) / 'monitor_inbox.jsonl'
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        w._monitor_inbox = str(path)
    previous_view = previous if use_previous else None
    with patch.object(watcher, '_fetch_robot_state',
                      side_effect=AssertionError('Replay must not fetch live robot state')):
        result = w._judge_one(1, snap, snap['ts'],
                             initial_snapshot=initial, target_instruction=row['instruction'],
                             prev_snapshot=previous_view)
    return {'actor':('Monitor+prev Watcher' if use_monitor else
                     ('previous-only Watcher' if use_previous else 'static Link baseline')),
            'previous_present':use_previous,
            'history_present': bool(use_monitor),
            'result':result, 'monitor': {'summary':narration if use_monitor else None,
                                       'period':period, 'infer_s':infer_s}}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--release', default=str(DEFAULT))
    ap.add_argument('--point-id', required=True)
    ap.add_argument('--goal', choices=['subtask','task'], default='subtask')
    ap.add_argument('--history-limit', type=int, default=3)
    ap.add_argument('--save-dir', default='')
    ap.add_argument('--bench-python', default='/tmp/cerebellum-watcher-bench-v2/src')
    ap.add_argument('--no-model', action='store_true', help='Validate and print only the bounded frames, skip model calls')
    args = ap.parse_args(argv)
    os.environ.setdefault('CEREBELLUM_DATA_ROOT',
                          str(REPO / 'var/platform-5006/data'))
    case = build_case(args)
    if args.no_model:
        args, row, snapshot, initial, settings, summary, period, inf, previous=case
        return {'source_instruction':row['instruction'], 'review_period':period}
    return [judge_from(case, use_monitor=False),
            judge_from(case, use_previous=True),
            judge_from(case, use_monitor=True, use_previous=True, out_dir=args.save_dir)]


if __name__ == '__main__':
    print(json.dumps(main(), ensure_ascii=False, indent=2))
