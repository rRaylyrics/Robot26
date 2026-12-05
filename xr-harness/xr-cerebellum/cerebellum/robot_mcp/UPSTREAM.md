# 来源

- Source: Robot Toolset MCP.
- 分支：`main`
- 提交：`d84ebc8481e29c2759c4ff89a235f99fe70e1dcb`
- 核对日期：2026-11-04
- 平台基线：`agent/xr-cerebellum` main `5eaa11e4d44f5bfdffe9cad3fb9892f1bdaeb4c2`

上述提交是初次引入的基线；当前源码还包含后续工具契约同步和平台适配，并非该提交的逐文件镜像。

上游源码的宿主适配：

1. `trajectory.py`：源码目录直接运行、没有安装包元数据时，版本记为 `0.3.0+vendored`。
2. `rap_server.py`：向宿主提供已创建的 RAP client / bridge 资源引用，供刷新、重连时关闭；RPC 与动作实现不变。
3. RAP `rap.proto` / `rap_pb2.py`：当前使用包含 Motion.PlanAction 的配套 RAP v2 快照，版本和哈希见 [SOURCE.md](src/robot_toolset_mcp/rap_protocol/SOURCE.md)。Python 描述符使用私有命名空间，与平台其他绑定共存；线上 gRPC 路径和字段编号不变。
4. `services.py`：只在使用旧版 RobotRpc 时导入旧 `motion.proto`；RAP 模式不导入这套旧协议，避免与平台已有的旧绑定冲突。

新增的 `platform_bridge.py` 管理平台设备选择、网关生命周期、工具目录和执行准入。`inventory.json` 是 RAP 工具与可选扩展的展示索引；实际暴露名称与 JSON Schema 始终取上游 MCP 的实时 `tools/list`。

旧版 CerebellumMotion 工具保留在上游源码中供参考，本次只接 RAP v2 路径，不注册旧 14D 动作别名。`forced-reasoning` 属于 Agent 侧实验插件，不属于这些机器人执行工具。

## 初次上层接入

- 同步当前十三工具契约（含平台安全停止）、动作规划预览、受限策略数值辅助和 Env/录像能力；停止、取消、重置保留在平台控制面。
- 加入逐会话工具选择、策略嵌套调用限制与契约快照校验。工具来源及配置见 [TOOL_PROFILES.md](docs/TOOL_PROFILES.md)。
- 此次提交只包含 MCP 客户端绑定及上层平台接入，不更新 RAP 服务端、RoboDojo 驱动或仿真渲染实现。

本次上层接入基于 main `7c19ff3`，提取自实验提交 `bfd9625` 的工具部分；未携带其中 agent_tasks.py、agent 执行类型和仿真改动。

## 2026-11-09：原 RAP 兼容与执行优化

在同事 `fix/mcp-usability-20261109` 的 System1／平台网关实现上叠加原 RAP 兼容补丁。现在也更新平台随附 RAP 服务端：可选 TCP／自动时长、PlanAction、缓存观测契约、终点核验、预览复用、空闲采图间隔和阶段计时。MCP 增加能力协商、动作恢复引用、模型回执投影与客户端超时建议。保留同事的安全停止、命令所有权、冻结 profile 和五个 wire 工具，不重新引入派生 Harness preset。

接口、开关、独立 Harness 依赖及验证限制见 [优化清单](docs/ROLLOUT_OPTIMIZATIONS.md)；协议新增字段、旧默认兼容及启用方式见 [RAP_COMPAT.md](docs/RAP_COMPAT.md)。这些是平台本地兼容增强，不能称为新的上游 RAP 发行版。
