# Robot MCP 工具

[English](README.md) | 中文

Cerebellum 将上游 Robot MCP 网关整合进 `/mcp`。侧栏「工具」显示用途、可用状态和参数。当前 RAP 部署见 [Cerebellum 部署指南](../../DEPLOY.md)，上游文档和兼容说明中的 RAP v2 指早期接入。

## 使用

1. 按平台 Quick Start 启动平台；Python 依赖沿用根目录 `requirements-platform.txt`。
2. 在「System 0 方案」注册并选择 RAP 执行端。
3. 打开侧栏「工具」，刷新目录后选择 System1 命名基线，或勾选工具形成自定义本地草稿，再生成同一 `/mcp` URL 与 `X-Tool-Profile` header 复制到外部 MCP 客户端。勾选不保存全局设置；未选择 profile 时保持原平台十工具。
4. Agent 先用 `robot_describe` 读取能力与坐标约定，再用 `robot_get_obs` 观测、`execute_action` 执行动作、`robot_env_state` 查看任务进度；无法确认终端时用 `robot_safe_stop` 停下来并等网关确认。

十三工具配置包括：`toolset_health`、`robot_describe`、`robot_status`、`robot_get_state`、`robot_get_obs`、`execute_action`、`robot_get_action_status`、`robot_env_describe`、`robot_env_state`、`robot_env_score`、`robot_get_recording`、`execute_policy`、`robot_safe_stop`。环境工具需要 RAP Env；录像工具需要配置只读录像目录，缺少时只从该配置中省略并显示原因，不再让整个 profile 不可用。安全停止、取消和重置由平台控制面/网关负责。

System1 profile 是同一 `/mcp` 服务上的直接 header 选择，不经过 Harness adapter、派生 preset 或额外进程。
选择说明见 [工具目录与配置](docs/TOOL_PROFILES.md)。
未绑定 profile 时保持原平台十工具；不增加执行类型、监督进程或任务归档流程。

## 安全边界与选择权威

- `/mcp` 只有在带有效 `X-Tool-Profile`（System1 冻结 manifest）时才发布机器人工具；未带 profile 的普通会话只保留平台 10 个核心工具和 RAP 动态工具，不会隐式获得机器人动作。
- `tools/list` 与 `tools/call` 都检查同一份冻结名单；未选工具、伪造 `actor`/`owner`/`lock_token`/`runtime`、或通过 `platform_control` 别名切换 System0/RAP/策略/租约都会被拒绝。
- 每个写调用绑定当前选中的 RAP runtime、动作 schema 哈希、平台命令网关的可撤销 owner 和持久 request_id。平台命令网关不可用时，重置/录像等纯写工具标记 `unavailable`；读与预览仍可用，确认写失败关闭。
- 缺失/歧义终端的动作流会让网关 latch `stop_unconfirmed`；之后机器人 MCP 和现有 UI 的所有运动下发都会在到达 RAP 前被拒绝，直到 `robot_safe_stop` 或平台 stop 拿到已确认停止。
- `robot_safe_stop` 不拿运行锁，按当前动作的精确设备地址停止；成功只在网关确认 runtime idle 且旧流退出后清空 barrier。

独立 stdio 适配器默认不代理机器人工具；需要时显式加 `--robot-tools`，并用 `CEREBELLUM_TOOL_PROFILE=system1-tools-<hash>` 绑定同一份冻结名单。命名 profile 需先经显式 prepare 冻结；MCP 加载只接受 hash，不会写盘或创建命名指针。复制的 public URL 来自浏览器/部署 origin，缺省为相对 `/mcp`。

工具清单见 [`inventory.json`](inventory.json)，上游完整说明见 [UPSTREAM_README.md](UPSTREAM_README.md)。平台已有的 `rap` / `motion_action` 等入口继续保留。

## 启用扩展

复制 [`platform.example.yaml`](platform.example.yaml)，填写需要的服务并设置：

```bash
export CEREBELLUM_ROBOT_MCP_CONFIG=/absolute/path/robot-mcp.yaml
```

在 `mcp.rap_extra_tools` 加入扩展名称，重启平台或在没有动作执行时刷新目录。分割、位姿、抓取、碰撞检查、Plan、VLM 和 VLA 分别需要对应服务；实现代码已经包含，模型服务和设备驱动由部署提供。

平台使用 **System 0 当前选中的 RAP 地址**，覆盖此配置中的 RAP 地址。更换执行端后重新拉取 MCP 工具目录；独立 stdio MCP 进程需要重新连接或重启以更新启动时注册的 schema。动作参数、单位、预览确认和图像内容块均复用上游实现。

动作与平台任务、遥操、回放共用执行闸；机器人写操作由平台命令网关分配可撤销 owner，并绑定同一 runtime/stop epoch。Stop / Cancel 不等待运行锁，只作用于当前动作的精确设备；暂停和恢复仍检查调用权限、租约及恢复确认。未走平台网关的写 RPC 会在上游客户端失败关闭。

扩展服务地址留空表示未配置，不自动连接 localhost。已有调用完成后才切换网关配置，避免上游共享 RPC 客户端的地址在调用中被替换。配置的 `policy_dir` 会保留。

平台原有 `rap_<capability>` 使用 `targets` 参数；上游可选别名使用 `batches`。为避免重名，上游别名在本平台显示为 `robot_mcp_rap_<capability>`，部署配置中仍填写上游名称。

## 数据与测试

上游调用记录、图像、完整回执和轨迹保存在 `${CEREBELLUM_DATA_ROOT}/robot_mcp/<endpoint-hash>/`（未设置数据根时采用平台默认目录）。

```bash
PYTHONPATH=cerebellum/robot_mcp/src python -m pytest \
  cerebellum/platform/tests/test_robot_tools.py \
  cerebellum/robot_mcp/tests/test_rap_mcp.py
cd web && pnpm test test/robotToolsPanel.test.ts && pnpm build
```

来源版本与适配改动记录在 [UPSTREAM.md](UPSTREAM.md)。

## 面向模型的回执精简

平台设置 `CEREBELLUM_ROBOT_MODEL_RECEIPTS=compact` 后，复用 `mcp_result_view.ReceiptStore` 保存完整 Robot MCP 回执，只缩短模型收到的首个 JSON 文本块。`full_receipt` 可由平台原有 attachment 接口读取；原始结构化回执、图片和上游轨迹不变。归档失败时返回原始回执，避免将已经执行的动作误报失败。

精简内容为录像文件列表、归档路径、哈希及规划搜索诊断。动作状态、错误原因、实测反馈、恢复用的请求 ID、完整标定和图像缩放变换仍保留。robot_describe、robot_env_describe 和显式录像查询保持完整，不要求二次查询才能理解动作规则。省略此设置仍为 full。

Harness 图片附件说明是另一层。支持该选项的 llm-pi-ai 插件可设置 `imageHandleMode: compact`，省略附件哈希、路径和复制编辑说明。它不要求设置 `maxRequestImages`，不改变保存的历史或图片数量；需要附件文件操作的通用 Agent 可继续使用 full。Responses 增量续接沿用原插件。

本次原 RAP 兼容更新与已做优化见 [优化清单](docs/ROLLOUT_OPTIMIZATIONS.md)，启用方式见 [RAP_COMPAT.md](docs/RAP_COMPAT.md)。
