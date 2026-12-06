# XR Brain 插件套件

小组 EX001 参赛配置由笔记本上的 XR Brain 规划和验收，官方 Client 在机器人侧发起 Wall-X 推理与执行。[Windows 操作台说明](../../../DESKTOP.zh.md)

[English](README.md) | 中文

套件为 XR Brain 提供 XR Agent 预设、Cerebellum 工具、邮箱、操作界面。可以通过 XR Harness 安装器安装，也可以安装到已有的 XR Brain profile。

完成 XR Brain 构建后安装：

    node contrib/xr-agent-plugin/install.mjs xr

通过 XR_CEREBELLUM_URL 设置 Cerebellum 地址，并在 Models 中配置模型供应商。使用 XR Harness 安装器可同时配置核心服务和对应的 RAP Runtime。

启动：

    node apps/cli/lib/bin.js --profile xr --no-open

语音输入使用 DSH 原版 Voice Input 的本地 SenseVoice。在插件中启用并准备模型。

参见[来源与署名](ORIGINS.md)和[各插件说明](packages/)。
