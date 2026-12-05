# Link / Monitor replay evidence

## Position

**Link judges; Monitor records.** Replay must not turn a later Monitor record into an earlier Watcher observation. The fast judge reads only Monitor observations whose target scope and physical observation interval precede its current decision. This keeps the recorder useful without borrowing future information.

## Offline reader

`recorded_observation_replay.py` restores triple-camera RGB from the actual `front.mp4`, `left.mp4`, `right.mp4`, and preserves each sample's camera id, timestamp, source timestamp, source sample sequence and measured state. It accepts no input instruction or API credentials. It is a decoder for recorded videos, not a control client. There are seven small contract tests that can run without any large external dataset:

```sh
PYTHONPATH=cerebellum/platform:cerebellum/tools/acceptance   python -m pytest -q cerebellum/tools/acceptance/test_recorded_observation_replay.py
```

A decoded snapshot is evidence for the same production `monitor_frames.observation` and/or `_judge_one`, using the existing configured model secrets. The decoder must not call live robot or fetch new robot state.

## Sequence required for meaningful A/B

1. Use a frozen recorded package and keep its publication time and image time sources explicit.
2. Monitor a selected short pre-action/release/partially-occluded window with the actual production frame selection and prompts.
3. Publish the narrative only for a later decision; use consistent task / step / correction IDs, max window cutoff, and bounded per-camera evidence references.
4. Replay Link using its own current frame, previous frame and measured state, including a case not all objects have completed.
5. Present monitoring and judging results separately; mind false-complete AND missed mistakes. Input this into the official `watcher-bench` scorer when a full formal dataset is available instead of reporting a substitute benchmark.
