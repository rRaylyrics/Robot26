---
kind: upgrade-guide
description: XR runtime compositions require session projections and token metering, with fewer passive camera frames by default.
---

# XR passive visual feedback

English | [中文](guide.zh.md)

## Change

`xr-runtime` requires `sessionProjections` and `tokenMeter`. The shipped XR profile already supplies both; custom compositions must mount their providers.

Periodic observations default to current camera views without the previous ten historical front-camera frames. Passive previews use JPEG quality 25, retaining original dimensions and verbatim source files. Each mail image reaches the model only on receipt. Later requests retain the text and original-file references. Progress mail attaches current camera views and retains the report period for on-demand history reads.

## Migration

1. In custom `cordis.yml` profiles mounting `xr-runtime`, enable `@deepseek-ai/dsh-session-projection` and `@deepseek-ai/dsh-token-meter` and their declared dependencies. The shipped `xr` profile needs no composition changes.
2. Review `xr-runtime` settings. `observationHistoryFrames: 0`, `observationJpegQuality: 25` are the defaults. `observationContextWindows` now controls retained startup snapshots and defaults to 1. Explicit saved overrides remain effective; set `observationHistoryFrames: 10` to request the former history count.
3. During an accepted run, confirm each routine observation contains the current image previews and `image_delivery.originals` with readable source paths. Request original detail with `read_image`, or historical frames with `look`. Confirm later model requests omit already seen mail images, even when no new mail arrives.
