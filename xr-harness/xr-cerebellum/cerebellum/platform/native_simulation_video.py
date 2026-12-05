"""Recording axes derived from native exposure clocks, never wall-rate guesses."""
import json
import math
from pathlib import Path

import recording_clock


def annotate(samples, package_dir):
    native = [s for s in samples if s.get('simulation_clock')]
    if not native:
        return samples
    clock = recording_clock.metadata(package_dir)
    if not clock or clock.get('status') != 'ready' or not clock.get('frozen'):
        raise ValueError('native exposure recording requires a sealed simulation clock')
    epoch, origin = clock['episode_id'], clock['origin_simulation_time_s']
    # Observation-only recording freezes without stopping external controllers.
    # Its last admitted exposure is additional native evidence, never a later
    # asynchronous RPC that might belong to another task.
    if clock.get('stop_boundary') == 'last_measured_sample':
        last = max((s['simulation_clock']['simulation_time_s'] for s in native
                    if s['simulation_clock']['episode_id'] == epoch), default=origin)
        if last > clock['simulation_time_s']:
            clock = {**clock, 'simulation_time_s': last, 'elapsed_s': last-origin,
                     'stop_boundary': 'last_admitted_native_exposure'}
            path = Path(package_dir)/'recording_clock.json'
            temporary = path.with_suffix('.exposure.tmp')
            temporary.write_text(json.dumps(clock)); temporary.replace(path)
    result = []
    for sample in samples:
        source = sample.get('simulation_clock')
        if not source:
            raise ValueError('mixed receipt and native exposure recording')
        step, dt, value = source['physics_step'], source['physics_dt_s'], source['simulation_time_s']
        if not all(isinstance(v, (int,float)) and not isinstance(v,bool) and math.isfinite(v)
                   for v in (step,dt,value)) or step < 0 or dt <= 0 or abs(step*dt-value) > 1e-8:
            raise ValueError('invalid native exposure axis')
        elapsed = (value-origin)*1000
        excluded = (source['episode_id'] != epoch or elapsed < -1e-6
                    or elapsed > clock['elapsed_s']*1000+1e-6)
        result.append({**sample, 'simulation_elapsed_ms': max(0., elapsed),
                       'simulation_segment_excluded': excluded})
    return result


def plan(samples, ctx):
    if not any(s.get('simulation_clock') for s in samples):
        return None
    samples = annotate(samples, ctx['package_dir'])
    clock = recording_clock.metadata(ctx['package_dir'])
    end = clock['elapsed_s']*1000
    rows = [s for s in samples if not s['simulation_segment_excluded']]
    rows.sort(key=lambda s: s['simulation_clock']['physics_step'])
    selected, seen = [], set()
    for sample in rows:
        identity = sample['simulation_clock']['physics_step']
        if identity in seen:
            continue
        seen.add(identity)
        # The endpoint exposure has a zero-length interval in [0, duration).
        # Keep it in the raw index; never extend the MP4 by a fictitious frame.
        if sample['simulation_elapsed_ms'] >= end-1e-7:
            continue
        selected.append({**sample, 'video_pts_ms': sample['simulation_elapsed_ms'],
                         'video_time_axis': 'simulation', 'video_end_ms': end})
    expected = math.floor(clock['elapsed_s']*30+1e-6)+1
    maximum_gap = max([rows[0]['simulation_elapsed_ms']] if rows else [end])
    for before, after in zip(rows, rows[1:]):
        maximum_gap = max(maximum_gap, after['simulation_elapsed_ms']-before['simulation_elapsed_ms'])
    if rows:
        maximum_gap = max(maximum_gap, end-rows[-1]['simulation_elapsed_ms'])
    report = dict(time_basis='simulation', episode_id=clock['episode_id'],
        origin_simulation_time_s=clock['origin_simulation_time_s'], duration_s=clock['elapsed_s'],
        synchronized=True, target_fps=30, distinct_physics_steps=len(seen),
        expected_samples_30fps=expected, missing_samples_30fps=max(0,expected-len(seen)),
        maximum_gap_ms=maximum_gap, complete_30fps=len(seen)>=expected and maximum_gap<=1000/30+1e-5,
        excluded_segments=sum(s['simulation_segment_excluded'] for s in samples),
        video_clock='native exposure physics steps; wall skip windows do not retime physics')
    ctx['native_exposure'] = report
    clock.update(video_time_basis='simulation', exposure_alignment='native_physics_step',
                 exposure_report='native_exposure.json')
    target = Path(ctx['package_dir'])/'recording_clock.json'
    temporary = target.with_suffix('.native.tmp');temporary.write_text(json.dumps(clock));temporary.replace(target)
    ctx['record_skip_frames'] = dict(kept=len(selected), dropped=len(samples)-len(selected),
                                      fps=30, time_basis='simulation')
    path = Path(ctx['package_dir'])/'native_exposure.json'
    temporary = path.with_suffix('.tmp');temporary.write_text(json.dumps(report));temporary.replace(path)
    return selected, 30


def video_metadata(window):
    if not window or window[0].get('video_time_axis') != 'simulation':
        return {}
    return dict(time_axis='simulation', duration_s=window[0]['video_end_ms']/1000,
        simulation_origin_s=window[0]['simulation_clock']['simulation_time_s']-window[0]['simulation_elapsed_ms']/1000,
        frame_presentation_ms=[s['video_pts_ms'] for s in window],
        frame_physics_steps=[s['simulation_clock']['physics_step'] for s in window],
        physics_dt_s=window[0]['simulation_clock']['physics_dt_s'],
        episode_id=window[0]['simulation_clock']['episode_id'])


def event_time_mapper(package_dir, samples):
    """Last measured native time for wall-stamped application events.

    Exact exposures bypass this mapping. Original event JSON still carries its
    source wall timestamp, so receipt-timed events are not exposure evidence.
    """
    from bisect import bisect_right
    clock = recording_clock.metadata(package_dir)
    if not clock or clock.get('video_time_basis') != 'simulation':
        return None
    points = []
    journal = Path(package_dir)/'recording_clock.jsonl'
    if journal.exists():
        for line in journal.read_text().splitlines():
            try:
                row = json.loads(line)
                points.append((row['received_at_unix_ms'], row['elapsed_ms']))
            except (ValueError, KeyError, TypeError):
                continue
    for sample in samples:
        if sample.get('simulation_clock') and not sample.get('simulation_segment_excluded'):
            points.append((sample['timestamp_unix_ms'], sample['simulation_elapsed_ms']))
    points.sort()
    walls = [p[0] for p in points]
    def project(wall_ms):
        index = bisect_right(walls, wall_ms)-1
        return max(0., min(clock['elapsed_s']*1000, points[index][1] if index >= 0 else 0.))
    return project
