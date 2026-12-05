# Shared WHEP media configuration recipe

Status: recipe and unit-regression scope only. This worktree did not start
MediaMTX, ffmpeg or a publisher, did not open a WHEP session, and did not run
browser or native video acceptance. Loading a valid file is configuration
validation, not proof that WHEP is playable.

## One MediaMTX per host

Run one pinned MediaMTX instance per host, not one per RAP runtime. RAP runtimes
share its RTSP ingress, API and WHEP origin; the bridge creates a separate path
for every adapter-owned runtime/camera pair:

```text
rap/<runtime_id>/<camera_id>
```

The WHEP endpoint is `.../rap/<runtime_id>/<camera_id>/whep`. Keep the runtime
identity and camera getters in the adapter. They are intentionally not accepted
by the JSON loader, so a deployment file cannot rename a runtime or supply a
camera accessor. Configure or allow the runtime path namespace in MediaMTX;
the shared service remains one host-level process.

The pinned service and its port/occupancy checks are in
[the operations recipe](../operations/whep-bridge.md). With the official
MediaMTX v1.21.3 deployment used for that recipe, the host-level endpoints are
RTSP `19520/TCP`, API `19620/TCP` on loopback, WHEP `19580/TCP`, ICE
`19540/UDP` and `19560/TCP`. The examples below use generic placeholders rather
than a private hostname, ownership log or credential.

## Explicit JSON file

`RAP_MEDIA_CONFIG` names the JSON file. It is not inline JSON and it is never
guessed from the working directory.

```sh
export RAP_MEDIA_CONFIG=/etc/rap/media.json
```

```json
{
  "enabled": true,
  "rtsp_base_url": "rtsp://127.0.0.1:19520",
  "mediamtx_api_url": "http://127.0.0.1:19620",
  "whep_base_url": "http://media.example:19580",
  "ffmpeg_path": "/usr/bin/ffmpeg",
  "fps": 15
}
```

Accepted keys are only `enabled`, `rtsp_base_url`, `mediamtx_api_url`,
`whep_base_url`, `ffmpeg_path` and `fps`. The first three URLs are required
when enabled; `ffmpeg_path` and `fps` default to the existing constructor
defaults (`ffmpeg`, `15.0`). `fps` must be finite, positive and at most `240`,
matching the existing `WhepBridge` constructor's `(0, 240]` compatibility
bound. `240` is accepted; a larger value fails closed in the loader so the
adapter cannot pass kwargs the real constructor would reject. Unknown keys,
wrong types, credentials/query/fragment in URLs and non-object JSON fail
closed. There is no network probe, ffmpeg lookup, publisher start or reload
during loading.

The external `mediamtx_api_url` key maps to the existing constructor argument
`api_url`. The loader's `bridge_kwargs()` returns a fresh dictionary containing
only `rtsp_base_url`, `whep_base_url`, `api_url`, `ffmpeg_path` and `fps`;
`runtime_id` and `cameras` never come from the file.

## Adapter integration

```python
from rap.media.config import load_media_config
from rap.media.whep import WhepBridge

loaded = load_media_config()          # or load_media_config(path, environ=...)
bridge = None
if loaded.config is None:
    if loaded.diagnostic:
        # Media-only diagnostic. Do not fail global Describe/Write/Read startup
        # and do not fabricate an endpoint or mark a stream ready.
        log_media_diagnostic(loaded.diagnostic)
else:
    try:
        bridge = WhepBridge(
            runtime_id=adapter_runtime_id,
            cameras={camera_id: get_latest_cached for camera_id in adapter_cameras},
            **loaded.config.bridge_kwargs(),
        )
        bridge.start()
    except Exception as exc:
        # Constructor/start failure is media-only. Keep control-plane startup
        # independent and log a stable, sanitized message; never raw exception
        # text, URLs, tokens or file contents.
        log_media_diagnostic(
            f"WHEP bridge setup failed ({type(exc).__name__}); media unavailable"
        )
        if bridge is not None:
            try:
                bridge.close()          # clean up any partially started bridge
            except Exception:
                pass
        bridge = None
```
The bridge's `start()` is explicit; a media failure leaves `bridge=None` and
does not abort Describe/Write/Read startup.

No environment variable, an empty path, or `"enabled": false` yields
`config=None` and `diagnostic=None`. A missing file or invalid content yields
`config=None` plus one sanitized diagnostic with no path, URL, token or file
contents. In both cases media is simply absent; control-plane startup continues.

## Cached source contract

Each camera getter passed to `WhepBridge` must be pure, non-consuming and
cheap: return the latest already-cached snapshot or `None`. It must not call
RAP `Read`, render, step physics, clear a cache, capture a new frame or reset
the source clock. An adapter that caches RGB may convert that same cached
snapshot to JPEG before returning it; the bridge still receives the existing
cached JPEG mapping described in
[the bridge API](../reference/whep-bridge-api.md). Preserve the source
`clock_id`, `time_source`, `timestamp_unix_ns` and capture identity on repeated
idle/duplicate frames; never reset the clock or replace the original capture
timestamp with a receipt or delivery time.

## Verification boundary

Direct unit regression is:

```sh
python -m pytest -q rap/tests/test_media_config.py -p no:cacheprovider
```

These tests prove only file parsing, strict schema/URL handling, precedence,
defaults, the `240` constructor compatibility bound, sanitization and
constructor-key mapping. They construct a bridge at the boundary without
starting a publisher, and are not video acceptance.

Actual MediaMTX path/track health, `autoChannel` behavior, browser reception,
decoded video track and browser fps remain **untested**. Browser track/fps
observations are separate acceptance evidence, not a manual receipt or a
startup gate. Do not describe Robo or X2Real as WHEP-ready based on this loader
or its tests.
