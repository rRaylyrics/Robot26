---
kind: upgrade-guide
description: XR fast fly dispatches directly before original-Agent review, removes reviewTimeoutMs and disables hedging by default.
---

# XR fast fly direct dispatch

English | [中文](guide.zh.md)

## Change

`xr-fast-fly` assembles the selected task skill, machine views and robot state in code, then exposes a single native `motion` queue submission to the Off/Low startup request. Independent visual checking and the dedicated semantic reviewer are removed. After dispatch, the original Agent resumes with its selected reasoning effort and full tools to review and hot-edit active or future tasks while execution continues.

The `reviewTimeoutMs` setting is removed. `hedgeEnabled` now defaults to false. Native permissions, device/state checks and result verification remain active; disabling fast fly does not stop an accepted queue.

## Migration

1. Remove `reviewTimeoutMs` from the `xr-fast-fly` configuration in your profile's `cordis.patch.yml` or deployment overlay.
2. Set `hedgeEnabled: true` explicitly if you want the previous competing-request behavior. Otherwise startup makes one model request. Optional `startupMaxTokens` bounds output, defaulting to 2048.
3. Rebuild and reinstall the XR bundle. For a task with fresh observations, confirm a native queue receipt precedes the original Agent's reasoning; normal Agent limits now govern post-dispatch review. See the [suite guide](../../../../contrib/xr-agent-plugin/README.md).
