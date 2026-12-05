---
kind: upgrade-guide
description: XR 运行时组合需要会话投影和 token 计量，默认减少被动相机帧数量。
---

# XR 被动视觉反馈

[English](guide.md) | 中文

## 变更

`xr-runtime` 需要 `sessionProjections` 和 `tokenMeter`。随包提供的 XR 配置已有这两个服务；自定义组合需要挂载对应提供方。

周期观测默认只取当前相机视图，不再附带此前的十张前视历史帧。被动预览使用 JPEG 质量 25，保留原始尺寸和逐字节一致的源文件。邮件图片仅在收到该邮件时发送给模型。后续请求保留文字和原图引用。中期邮件附当前相机画面，保留报告的历史时间范围以供按需回查。

## 迁移

1. 自定义 `cordis.yml` 中若挂载 `xr-runtime`，需启用 `@deepseek-ai/dsh-session-projection`、`@deepseek-ai/dsh-token-meter` 及其声明的依赖。随包提供的 `xr` 配置不需要修改组合。
2. 检查 `xr-runtime` 设置。默认值为 `observationHistoryFrames: 0`、`observationJpegQuality: 25`。`observationContextWindows` 现在控制启动快照保留数，默认值为 1。已保存的显式覆盖仍生效；设置 `observationHistoryFrames: 10` 可请求此前数量的历史帧。
3. 在受理的 run 中，确认每次例行观测包含当前预览图，以及 `image_delivery.originals` 中可读取的原图路径。用 `read_image` 获取原图细节，或用 `look` 请求历史帧。确认没有新邮件时，后续模型请求也不再发送已看过的邮件图片。
