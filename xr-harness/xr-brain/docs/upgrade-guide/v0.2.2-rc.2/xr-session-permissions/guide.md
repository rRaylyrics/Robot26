---
kind: upgrade-guide
description: The session permission selector replaces the XR permissionMode setting for platform writes.
---

# XR session permissions

English | [中文](guide.zh.md)

## Change

XR-Agent and Fast-fly both use the active session permission preset for writes. Read Only blocks writes, Workspace Write requests approval, and Full access submits through Cerebellum's native authorization without an additional prompt. Every preset permits emergency stop.

## Migration

1. Remove `harness.permissionMode` from the site file and `permissionMode` from any XR-Agent or XR preset profile overlay. These keys no longer grant or restrict writes.
2. Choose a permission preset in the current XR-Agent session. With a mock device, verify that Full access can submit a queue and that switching to Read Only blocks subsequent writes. See the [XR-Agent permissions](../../../../contrib/xr-agent-plugin/packages/xr-agent/README.md).
