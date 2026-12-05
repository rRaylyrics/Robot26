---
kind: upgrade-guide
description: XR 快飞改为先直接下发、再由原 Agent 复核，移除 reviewTimeoutMs，并默认关闭竞争请求。
---

# XR 快飞直接下发

[English](guide.md) | 中文

## 变更

`xr-fast-fly` 由代码编排选中的任务 skill、机器视图与机器人状态，Off/Low 快启动请求只提供一次原生 `motion` 队列提交。独立视觉检查与专用语义复核会话已移除。下发后原 Agent 恢复用户选中的思考档位与完整工具，在执行期间复核并热改当前或待执行任务。

`reviewTimeoutMs` 配置已移除，`hedgeEnabled` 默认改为 false。原生权限、设备/状态检查及结果验证保持生效；关闭快飞不会停止已受理的队列。

## 迁移

1. 从 profile 的 `cordis.patch.yml` 或部署 overlay 的 `xr-fast-fly` 配置中移除 `reviewTimeoutMs`。
2. 需要保留原竞争请求行为时显式设置 `hedgeEnabled: true`；否则快启动只发一次模型请求。可选的 `startupMaxTokens` 限制输出长度，默认 2048。
3. 重新构建并安装 XR 套件。以具备新鲜观测的任务确认原生队列回执早于原 Agent 的思考；下发后的复核改用普通 Agent 限制。详见[套件说明](../../../../contrib/xr-agent-plugin/README.zh.md)。
