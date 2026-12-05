import {expect,it} from 'vitest';
import {projectNativeSimulationReplay} from '../src/nativeSimulationReplay';
import type {ReplayTimeline} from '../src/replayTimeline';

it('projects exposure, measured motion and playback onto native time without retiming archive payloads',()=>{
  const source={started_at_unix_ms:100000,ended_at_unix_ms:120000,duration_s:20,
    videos:{front:{time_axis:'simulation',frame_presentation_ms:[0,100/3,200/3],
      frame_sample_ms:[101000,110000,118000],source_frames:{'101000':0,'110000':1,'id:original':1}}},
    native_exposure:{origin_simulation_time_s:1,duration_s:.1},
    native_frame_samples:[{at_ms:101000,elapsed_ms:0,physics_step:120},
      {at_ms:110000,elapsed_ms:100/3,physics_step:124,applied_action:{completed_unix_ns:'109990000000',simulation_time_s:1+1/30}},
      {at_ms:118000,elapsed_ms:200/3,physics_step:128}],
    recording_clock:{anchors:[[100000,0],[105000,0],[119000,100]]},
    actions:[{start_ms:109999,end_ms:119001,event:{start_ms:109999}}],
    motion:{points:[{at_ms:110000}]},frame_samples:[{at_ms:118000}],idle_ranges:[{start_ms:100000,end_ms:105000}],
    video_skip:{ranges:[{start_ms:100000,end_ms:105000}]},
  } as unknown as ReplayTimeline;
  const saved=JSON.stringify(source),result=projectNativeSimulationReplay(source);
  expect(result.duration_s).toBe(.1); expect(result.ended_at_unix_ms).toBe(100100);
  expect(result.motion?.points[0]?.at_ms).toBeCloseTo(100000+100/3);
  expect(result.frame_samples[0]?.at_ms).toBeCloseTo(100000+200/3);
  expect(result.actions[0]?.start_ms).toBeCloseTo(100000+100/3);
  expect((result.actions[0] as any).event.start_ms).toBe(109999);
  expect(result.videos.front?.source_frames?.['id:original']).toBe(1);
  expect((result.videos.front as any)?.frame_sample_ms).toEqual([100000,100000+100/3,100000+200/3]);
  expect(result.video_skip?.ranges).toEqual([]);expect(result.idle_ranges).toEqual([]);
  expect(JSON.stringify(source)).toBe(saved);
});
it('leaves legacy wall and compressed recordings intact',()=>{
  const source={videos:{front:{time_axis:'compressed'}}} as unknown as ReplayTimeline;
  expect(projectNativeSimulationReplay(source)).toBe(source);
});
