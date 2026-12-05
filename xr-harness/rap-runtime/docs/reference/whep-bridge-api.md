# `rap.media.whep` API (integration-fixed)

Status: shared implementation under Preparatory review (base `92033f9` plus
narrow corrections). No live ffmpeg publisher, MediaMTX, browser, X2Real,
RoboVerse or native acceptance has been run here. Developer regression is
`rap/tests/test_media_whep.py`; fake processes/API payloads are the default, and one
opt-in CPU-ffmpeg timeline test needs a real JPEG path. Operations recipe:
[whep-bridge.md](../operations/whep-bridge.md).

```python
from rap.media.whep import WhepBridge

bridge = WhepBridge(
    cameras={                       # Mapping[str, Callable[[], Mapping | None]]
        "camera.front": get_latest, # pure, non-consuming cached getter
    },
    runtime_id="robodojo-test",
    rtsp_base_url="rtsp://127.0.0.1:19520",
    whep_base_url="http://127.0.0.1:19580",
    api_url="http://127.0.0.1:19620",
    ffmpeg_path="ffmpeg",
    fps=15,
)
bridge.start()                      # explicit; one owned ffmpeg per camera
...
bridge.diagnostics()                # no socket / ffmpeg / new capture
bridge.candidate_descriptors()      # all candidates + factual gates
bridge.stream_descriptors()         # available public WHEP descriptors
report = bridge.close()             # stdin -> terminate/wait -> kill/wait
```

Optional acceptance evidence only (never required by any ready/availability/
descriptor/start/restart/reset/switch path):

```python
bridge.record_browser_observation(actual_browser_observation)
```

## Camera getter

Called only by the publisher thread after `start()`. It must be pure and
non-consuming: no Read RPC, render, simulation step, cache clear or capture.
Repeating the identical cached frame is allowed. `None` means no cache/not ready
and withdraws availability.

A non-`None` mapping must contain:

| Field | Contract |
|---|---|
| `data` | JPEG bytes; SOI/EOI checked, not decoded by this module |
| `encoding` | exactly `jpeg` |
| `timestamp_unix_ns` | positive int, original source capture time |
| `width`, `height` | positive ints |
| `clock_id` | non-empty source clock id |
| `time_source` | non-empty source provenance |
| optional `source_id`, `runtime_id` | preserved strings |
| optional `capture_sequence` | int/str actual capture identity |
| optional `frame_id` | coordinate frame, **not** a capture sequence |

Deduplication uses `(source identity, capture_sequence)` when present, otherwise
`(source identity, timestamp_unix_ns)`. `frame_id` is never a sequence. On a
duplicate the original timestamp/clock/time-source/source identity are
preserved; `capture_count` does not increase. `published_count` counts
successful complete JPEG writes, including repeated idle frames, and is separate
from captures. A width/height/frame/clock/source change is a reconfiguration:
the encoder restarts with a new publisher generation. Receipt times are never
substituted for capture timestamps and no cross-clock age is assumed.

Encoded video PTS is *not* the original capture timestamp. The encoder input uses
ffmpeg's wall-clock-at-pipe-read timestamps (`-use_wallclock_as_timestamps 1`)
and passes a VFR timeline (`-vsync vfr`), so a slow getter or write backpressure
spaces frames by actual delivery time instead of assigning one `1/fps` step per
written frame. Repeating an identical cached frame may advance video PTS at the
publish cadence, but it never changes capture identity, `capture_count`,
`last_capture_timestamp_unix_ns` or the preserved `last_frame` metadata.
`max_rate_hz` / `fps` is an upper bound: when the getter is slower than that rate,
the delivered stream is genuinely slower rather than a compressed-time replay.
No original capture timestamp is attached to, or invented for, an encoded
frame.

## Availability vs acceptance evidence

`stream_descriptors()` emits a public descriptor only when all are true:

1. the getter returned a valid cached JPEG and `source_ok` is true;
2. this camera owns a live encoder and published at least one complete JPEG
   frame in the current publisher generation;
3. the actual MediaMTX `/v3/paths/list` reports the per-camera path `ready` with
   a valid video track.

A URL or a running process alone is not enough. Source/encoder/API failures
withdraw availability. `ready` is running availability, not whole-RAP or native
verification. Public descriptors always report `verification: "untested"` here;
the adapter may attach separate actual-verification metadata without changing
this module's readiness.

`record_browser_observation()` is optional evidence collection. It validates a
structured actual-browser track/decoded-frames/fps observation bound to the
current endpoint/generation, stores it in diagnostics under
`browser_observation`, and returns `availability_changed: false`. It never gates
startup, restart, reset, switching, `ready`, `stream_descriptors()` or
`candidate_descriptors()`. There is no receipt file/approval flow.

## Methods and diagnostics

- `start() -> dict`: idempotent; starts API monitor + one publisher thread per
  camera. No MediaMTX/ffmpeg starts from construction, `diagnostics()` or
  descriptors.
- `close() -> dict`: idempotent cooperative shutdown. `closed` is false and
  `unreaped` names cameras if a process could not be reaped; such a camera will
  not spawn a replacement encoder. A writer that still owns stdin makes close
  defer the fd close, set the same reaping barrier, and return in bounded time
  instead of closing a file descriptor another process could reuse.
- `diagnostics()` / `health()`: pure snapshot. Per camera: `state`, `ready`,
  `reason`, `source_ok`, `encoder_running`, `barrier`, `generation`,
  `generation_published_count`, `encoder_stderr_generation`,
  `encoder_stderr_tail`, `api_ready`, `api_video_ready`, `api_tracks`,
  `api_error`, optional `browser_observation`, counts, `last_error`, preserved
  `last_frame` metadata and endpoint.
- `candidate_descriptors() -> list[dict]`: all cameras with `endpoint`,
  `publisher_generation`, factual gates and `verification: "untested"`. When an
  encoder has emitted stderr, it also carries a bounded `encoder_stderr`
  `{generation, tail}` view.
- `stream_descriptors() -> list[dict]`: available cameras only. Keys:
  `instance_id`, `endpoint`, `port`, `transport` (`whep`), `encoding` (`h264`),
  `media_type` (`application/sdp`), `max_rate_hz`, `codecs`, `ready`,
  `verification`, `publisher_generation`.
- `record_browser_observation(observation) -> dict`: optional evidence; never a
  readiness gate.

Adapter registration and `pb.Channel` conversion remain adapter-owned:
`pb.Channel(transport="whep", endpoint=endpoint, port=port, encoding="h264")`.

The module imports only the standard library. It never imports GPU, renderer,
simulator, ROS, OpenCV or an adapter. Missing ffmpeg/libx264/MediaMTX/API path/
source/invalid JPEG is unavailable, never ready. Encoder stderr is drained
continuously by one bounded per-generation reader thread (never an unbounded
pipe buffer); the retained tail is at most 8 lines (about 1 KiB), is bounded
before it is published, and has URLs, credentials and secret-looking assignments
removed.
Unit fake JPEG headers are development regression only, not actual
transport/browser/native acceptance.
