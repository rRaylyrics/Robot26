# Public WHEP recipe: external MediaMTX + CPU ffmpeg

Status: recipe only. Nothing here was downloaded, deployed or started in this
worktree. No SSH, remote install, browser or native acceptance was performed.
The bridge module never starts MediaMTX and never downloads packages/binaries.

## Pinned service

- Official release: <https://github.com/bluenviron/mediamtx/releases/tag/v1.21.3>
- Official checksums: <https://github.com/bluenviron/mediamtx/releases/download/v1.21.3/checksums.sha256>
- Linux amd64 asset:
  `https://github.com/bluenviron/mediamtx/releases/download/v1.21.3/mediamtx_v1.21.3_linux_amd64.tar.gz`
  (use the matching `linux_arm64` asset on arm64).
- Keep the binary outside the product repo, e.g.
  `/opt/media-whep/mediamtx-v1.21.3/`. Verify the checksum before use:

```sh
mkdir -p /opt/media-whep && cd /opt/media-whep
curl -fLO https://github.com/bluenviron/mediamtx/releases/download/v1.21.3/checksums.sha256
curl -fLO https://github.com/bluenviron/mediamtx/releases/download/v1.21.3/mediamtx_v1.21.3_linux_amd64.tar.gz
sha256sum -c checksums.sha256 --ignore-missing
tar -xzf mediamtx_v1.21.3_linux_amd64.tar.gz -C /opt/media-whep/mediamtx-v1.21.3
```

This recipe runs a native external process. It does not require changing a target installation to this packaging choice or adding global firewall/sysctl settings; backend-owned deployment recipes may use their explicitly configured packaging.

## Ports and occupancy first

Default assignment for this recipe:

| Use | Address |
|---|---|
| RTSP (publisher ingress) | `127.0.0.1:19520` TCP |
| WHEP HTTP | `0.0.0.0:19580` TCP |
| MediaMTX API | `127.0.0.1:19620` TCP |
| ICE UDP | `19540` UDP |
| ICE TCP | `19560` TCP |
| Additional host | `192.0.2.10` |

Allowed future ranges: RTSP TCP `19520-19539`, ICE UDP `19540-19559`, ICE TCP
`19560-19579`, WHEP HTTP `19580-19599`, API `19620-19629`.

Check actual bind occupancy before starting (run on the target host):

```sh
for p in 19520 19560 19580 19620; do ss -H -lntp "sport = :$p"; done
for p in 19540; do ss -H -lnup "sport = :$p"; done
```

`/proc/net` fallback:

```sh
python3 - <<'PY'
targets = {19520, 19540, 19560, 19580, 19620}
for name in ("tcp", "tcp6", "udp", "udp6"):
    try:
        rows = open(f"/proc/net/{name}").read().splitlines()[1:]
    except OSError:
        continue
    for row in rows:
        fields = row.split()
        if len(fields) < 2:
            continue
        local = fields[1]
        port = int(local.rsplit(":", 1)[1], 16)
        if port in targets:
            print(name, port, local, "state", fields[3] if len(fields) > 3 else "")
PY
```

No remote occupancy check was made from this worktree; only the coordinator-local
port range was checked and was free. Confirm the target before starting.

## MediaMTX config

Use [`mediamtx.example.yml`](../../rap/media/mediamtx.example.yml). It disables RTMP/HLS/SRT/MoQ
and extra RTSP UDP, binds RTSP and API to loopback, and exposes only the chosen
WHEP/ICE ports. Add the real per-camera paths as `source: publisher` entries.
Keep `webrtcAllowOrigins` tightened for the actual browser origin if possible.

Start it explicitly in its own directory/process, for example:

```sh
cd /opt/media-whep/mediamtx-v1.21.3
./mediamtx /opt/media-whep/mediamtx.yml
```

The bridge module accepts `api_url`, `rtsp_base_url` and `whep_base_url`; it
never starts this service implicitly.

## ffmpeg

Use a CPU libx264 build; the existing remote `/usr/bin/ffmpeg` 4.4.2 is reported
to have libx264. Verify without downloading anything:

```sh
/usr/bin/ffmpeg -hide_banner -encoders 2>/dev/null | grep libx264
```

`WhepBridge(..., ffmpeg_path="/usr/bin/ffmpeg", fps=15)` feeds each JPEG to one
owned `ffmpeg -f image2pipe -vcodec mjpeg -use_wallclock_as_timestamps 1 ... -vsync vfr
-c:v libx264 ... -f rtsp -rtsp_transport tcp` process. The wall-clock input
timestamps make each encoded frame reflect when ffmpeg actually read it, and VFR
passes that pacing through; without them, `image2pipe` assigns sequential
`1/fps` PTS and a slow getter or backpressure compresses video time relative to
the wall clock. Encoded video PTS is delivery/presentation time, never the
original camera capture timestamp; the original timestamp, capture identity and
sequence remain diagnostics metadata only. `fps` is a maximum publishing rate,
not a guarantee that a slow cached getter produced that many distinct captures.
The module reports missing ffmpeg/libx264/API path/source as unavailable; it does
not fetch binaries. Encoder stderr is drained into a bounded per-generation tail
with URLs/credentials removed so a missing codec, rejected RTSP path or refused
port is visible without leaking the endpoint into a public descriptor.

The publisher's non-blocking JPEG pipe write is bounded. The default is
`max(0.25, 2 / fps)` seconds; deployment JSON may explicitly set
`write_timeout_s` in `(0, 10]`. Zero, negative, non-finite, non-numeric and
unbounded values are rejected. A longer budget tolerates measured transient
encoder backpressure; it is not proof of capture or browser frame rate and must
not be used to hide a stalled encoder. `diagnostics()` retains `stop_count` and
`last_stop_reason`, plus `write_timeout_s`, last/max total write duration,
last/max individual backpressure wait and wait count. Successful writes never
clear the historical stop reason/count.

## Integration and acceptance boundary

```python
from rap.media.whep import WhepBridge

bridge = WhepBridge(
    cameras={"camera.front": get_latest_cached},
    runtime_id="site-runtime",
    rtsp_base_url="rtsp://127.0.0.1:19520",
    whep_base_url="http://192.0.2.10:19580",
    api_url="http://127.0.0.1:19620",
    ffmpeg_path="/usr/bin/ffmpeg",
    fps=15,
)
bridge.start()
```

A public descriptor appears when the real cached source, live owned encoder with
at least one complete published frame in the current generation, and the actual
MediaMTX API path with a valid video track are all true. The public
`verification` field stays `"untested"`; this module does not claim whole-RAP or
native verification. A browser track/decoded-frames/fps observation is real
acceptance evidence, not a startup gate; if collected, it is separate metadata
and must not be used to pretend native acceptance happened.

After startup, verify independently:

1. `bridge.diagnostics()` shows `encoder_running`, `generation_published_count`,
   `api_ready`, `api_video_ready`.
2. MediaMTX API `GET http://127.0.0.1:19620/v3/paths/list` reports the path ready
   with a valid video track.
3. Root CUA opens the actual WHEP endpoint in a real browser and records actual
   video track, decoded frames and fps. This has not been run here.

Actual live G/RoboVerse provider + browser acceptance remains pending.

## Developer regression boundary

Run only the scoped unit check:

```sh
python -m pytest -q rap/tests/test_media_whep.py -p no:cacheprovider
```

An opt-in local CPU-ffmpeg timeline check uses one real acquired JPEG (the path
is never committed) and deliberately compares regular delivery with 200 ms
per-frame delivery:

```sh
RAP_WHEP_REAL_JPEG=/path/to/actual_acquired.jpg \
RAP_WHEP_FFMPEG=/opt/homebrew/bin/ffmpeg \
RAP_WHEP_FFPROBE=/opt/homebrew/bin/ffprobe \
python -m pytest -q \
  rap/tests/test_media_whep.py::test_actual_ffmpeg_wallclock_preserves_wall_intervals_for_real_jpeg \
  -p no:cacheprovider
```

That test checks packet PTS against measured first-to-last write wall time and
verifies the old sequential-PTS command compresses a 200 ms cadence to roughly
one third of wall time while the fixed command does not. It proves encoder
timeline engineering only; it is not a live camera, MediaMTX, WHEP or browser
acceptance. Fake JPEG headers/processes/API payloads remain development
regression only, never actual WHEP, browser or native acceptance. The preserved
first red was a width change under the same capture sequence correctly raising
`_SourceReconfigured`; the test was corrected to repeat the unchanged source
configuration and change only the incoming timestamp, proving no
capture-timestamp restamp.
