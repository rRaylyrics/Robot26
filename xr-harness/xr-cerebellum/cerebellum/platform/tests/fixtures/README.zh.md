# 平台回归样本

[English](README.md) | 中文

- `roboverse/`：合成 RAP v3 Describe 数据，由能力发现测试使用，不代表在线实例。
- `rap/`：对应测试使用的协议样本。

平台不包含 RAP Runtime 源码。旧 v2 快照及依赖它的 Desktop Mock 验收脚本已移除；历史证据仍保留。少量旧 wire 集成测试仅在显式提供外部固定版本 checkout 时运行（如 `RAP_V2_COMPAT_ROOT`），默认不获取或部署旧 Runtime。

当前机器人连接由 XR Harness 总仓中的 `rap-runtime/` 组件启动的 RAP v3 服务。
