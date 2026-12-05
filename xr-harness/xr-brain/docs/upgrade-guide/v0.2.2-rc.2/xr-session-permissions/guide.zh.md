---
kind: upgrade-guide
description: XR 平台写入改用当前会话的权限选择器，移除 permissionMode 配置。
---

# XR 会话权限

[English](guide.md) | 中文

## 变更

XR-Agent 和快飞统一按当前会话的权限预设控制写入。「仅可查看」限制写入，「工作区内修改」请求审批，「完全权限」直接提交给 Cerebellum 校验授权。所有预设都可使用急停。

## 迁移

1. 从站点文件中移除 `harness.permissionMode`，并从 XR-Agent 或 XR 预设的 profile 覆盖配置中移除 `permissionMode`。这些键已不再控制写入权限。
2. 在当前 XR-Agent 会话中选择权限预设。使用模拟设备验证「完全权限」可提交队列，切换到「仅可查看」后拒绝后续写入。参见 [XR-Agent 权限说明](../../../../contrib/xr-agent-plugin/packages/xr-agent/README.zh.md)。
