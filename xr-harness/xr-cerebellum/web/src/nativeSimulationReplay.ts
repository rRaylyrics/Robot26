import type { ReplayTimeline } from './replayTimeline';

/** An in-memory display projection. Archive timestamps and raw event payloads
 *  stay intact; exposure samples use their actual native physics times. */
export function projectNativeSimulationReplay(source: ReplayTimeline): ReplayTimeline {
  const native = source.native_exposure;
  const origin = source.started_at_unix_ms;
  if (!native || origin == null || !Object.values(source.videos).some(v => v?.time_axis === 'simulation')) return source;
  const exact = new Map<number, number>();
  const points: [number, number][] = [...(source.recording_clock?.anchors ?? [])];
  for (const frame of source.native_frame_samples ?? []) {
    exact.set(frame.at_ms, frame.elapsed_ms);
    points.push([frame.at_ms, frame.elapsed_ms]);
    const applied = frame.applied_action;
    if (applied && typeof applied.completed_unix_ns === 'string') {
      points.push([Number(BigInt(applied.completed_unix_ns) / 1000000n),
        (applied.simulation_time_s - native.origin_simulation_time_s) * 1000]);
    }
  }
  points.sort((a,b) => a[0]-b[0]);
  const map = (at: number): number => {
    const precise = exact.get(at);
    if (precise != null) return origin+precise;
    let lo=0, hi=points.length;
    while (lo<hi) {const mid=(lo+hi)>>>1; if (points[mid]![0]<=at) lo=mid+1; else hi=mid;}
    return origin+Math.min(native.duration_s*1000, Math.max(0, lo ? points[lo-1]![1] : 0));
  };
  const keys = new Set(['at_ms','start_ms','end_ms','exec_start_ms','exec_end_ms','requested_ms',
    'applied_ms','effective_ms','effective_end_ms','physical_ms','physical_end_ms']);
  const raw = new Set(['event','events','mail','raw','payload','applied_action','simulation_clock']);
  const project = (value: any): any => {
    if (Array.isArray(value)) return value.map(project);
    if (!value || typeof value !== 'object') return value;
    const result: any = {...value};
    for (const [key,item] of Object.entries(value)) {
      if (keys.has(key) && typeof item === 'number') {result['source_'+key]=item;result[key]=map(item);}
      else if (!raw.has(key)) result[key]=project(item);
    }
    return result;
  };
  const result = project(source) as ReplayTimeline;
  result.started_at_unix_ms=origin;
  result.ended_at_unix_ms=origin+native.duration_s*1000;
  result.duration_s=native.duration_s;
  result.video_t0_ms=origin;
  result.presentation_time_basis='simulation';
  if (result.video_skip) result.video_skip={...result.video_skip, ranges: []};
  result.idle_ranges=[]; // Inference/idle holds already consume zero native time.
  result.videos=Object.fromEntries(Object.entries(source.videos).map(([name,video]) => [name, video ? {
    ...video, t0_unix_ms: origin,
    frame_sample_ms: video.frame_presentation_ms?.map(t=>origin+t) ?? [],
    frame_time_ms: video.frame_presentation_ms?.map(t=>origin+t) ?? [],
    source_frames: Object.fromEntries(Object.entries(video.source_frames ?? {}).map(([at,index])=>[/^\d+(?:\.\d+)?$/.test(at) ? String(map(Number(at))) : at,index])),
  } : video]));
  return result;
}
