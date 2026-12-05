> Historical v2 compatibility notes. The bundled Runtime has been removed. Use root DEPLOY.md and the independent pinned RAP v3.

# Robot MCP 与平台原 RAP 的兼容增强

基于 `fix/mcp-usability-20261109` 的 System1 接口，向平台随附 RAP v2 加入可协商的 TCP、自动动作时长和只读规划。保留同事的 5 个平台 wire 入口、13 个机器人工具、命令网关和冻结 profile；不恢复 DSH 本地工具目录或派生 Harness preset。

## 如何启用

1. 用平台随附的 `cerebellum/rap_runtime` 启动 RoboDojo RAP（依赖包含 `.[robodojo]`）。
2. 在平台 System 0 连接并选择它，刷新工具目录，选择 `system1-robot-v1`（旧 `robot-direct-v1` 为别名），把平台返回的 MCP URL／X-Tool-Profile 配入已有 Agent 客户端。
3. `robot_describe` 会从后端实际能力中构造模型可见契约，重要单位、坐标、完成规则仍在首次查询中返回。
4. 后端声明 `agent_action_defaults` 时，Robot MCP 将这些选择固定在 schema 中并在每个请求中显式发送。模型不需要设置单次动作步数。

```json
{"batches":[[{"instance_id":"left","capability":"move_eef","action":{"target_pose":[0,0,0.8,0,0,0,1]}}]],"confirm_motion":false}
```

该示例只做规划预览；目标须依据实际观测选取。后端支持时，实际 RPC 参数自动补上
`duration_mode="auto"`、`pose_reference="grasp_center"`、`require_gripper_reached=false`。
显式传入冲突参数会在 MCP 侧拒绝，避免模型使用一套说明却执行另一套坐标。
`confirm_motion=true` 才执行；默认执行重新规划；明确启用复用后，仅完全匹配当前状态的预览轨迹可消费一次。

## 同时兼容旧调用

| 客户端与服务端 | 行为 |
| --- | --- |
| 旧 MCP → 更新后的 RAP | 原生 EEF、steps 默认 10、原完成条件 |
| Robot MCP → 更新后的 RAP | 后端声明后启用 TCP／自动时长，回执分开报告手臂和夹爪 |
| Robot MCP → 未更新 RAP | 保持后端原契约；不凭地址推测 TCP 或自动时长；规划接口缺失则明确返回仅做 schema 校验 |

因此只更新 MCP 不能让旧服务凭空获得增强行为；还需将这个兼容补丁部署到所选 RAP 服务。
RAP 协议仍为 v2：新增可选 RPC `Motion.PlanAction`、Describe 能力标识与 Read 可选字段，保留旧字段编号和 RTC chunk。
新服务也可以同时服务旧 `rap` / `motion_action` 工具；没有全局切换坐标或时长规则。

## 本次边界

- cuRobo、原有 fallback、碰撞范围和底层路径执行不替换。
- 旧 `end_pose` 不改名、不改坐标；新 `tcp_pose` 单独提供。
- 去掉新 MCP 的单次固定步数限制，保留整回合官方预算。
- 观测 `max_age_ms=0` 仅在 RoboDojo 明确声明支持时转换为 `accept_cached=true`；旧后端仍按其默认时效。
- 录像、动作期间采集、渲染画质和历史恢复沿用原实现；可单独降低静止重复采图频率。

底层实现及验收范围见 [RoboDojo 兼容契约](../../rap_runtime/machine/robodojo/AGENT_COMPAT.md)。

## 请求等待与中断查询

目录和生成连接信息中的 `tool_call_timeout_ms` 给出客户端等待建议：不短于底层 RPC／策略上限，加 30 秒收尾余量。它不是 MCP header，也不会自动修改外部客户端。XR-Harness MCP 插件要配置对应的 `toolCallTimeoutMs`，其他客户端应用自己的请求超时选项，避免默认 60 秒先于运动结束。

Robot MCP 在请求发出前保存 request ID，接到 action ID 后更新持久引用，状态查询返回 `last_action_reference`。中断后先查动作状态，不凭传输失败重复动作。持久引用不等于 RAP 内存去重跨重启，也不是物理状态快照。

## 本地与仿真验证

RAP 完整回归 544 passed、1 skipped，另 12 个子测试通过；平台工具／网关／回执最终检查 191 passed。详细检查见 [优化清单](ROLLOUT_OPTIMIZATIONS.md)。

Robot MCP 全套 200 passed、8 skipped、35 个子测试通过；另 3 项失败在未修改的同事基线 `9cc8090d` 原样复现：版本号断言、图片文字快照未包含尺寸、缺失上游示例 `mcp.yaml`。没有删除或放宽这些测试。

原 18978 部署已验证资产 TCP、自动时长、超过 60 秒的运动和终点核验；尚不能声称完整任务成功。整合分支尚未替换这个运行实例，新增命令网关链的完整仿真验收须单独进行。运行环境使用已有 Isaac 6.0.1 兼容补丁，该部署补丁和机器人／场景资产不随本次提交打包。
