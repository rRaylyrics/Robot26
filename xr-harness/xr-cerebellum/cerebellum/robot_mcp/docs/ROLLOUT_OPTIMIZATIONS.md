# Astra rollout：当前实现与优化清单

核对日期：2026-11-09。对象是平台原流程上的 Robot MCP／RAP 兼容增强，不是另一个 Agent 循环。

版本关系：平台原基线 `7c19ff3d` → 早上已推工具目录与平台回执 `098d4db9` → 同事 System1 分支 `9cc8090d` → 本次整合。原 18978 仿真实例使用 `b91fa394` 及独立 Harness 插件；本次 push 不热替换运行实例。

## 一、平台仍负责什么

```text
已有 Harness / 任意 MCP 客户端
  → 平台 /mcp + 冻结 X-Tool-Profile
  → Robot MCP 的能力转换与回执
  → 平台原命令网关、所有权、停止与运行互斥
  → 平台随附 RAP v2（Motion / State / Env）
  → RoboDojo 原规划器和执行器
```

本次没有增加 `execution_scheme=agent`、专用任务监督、独立 Agent 循环或新的评分方式。任务／控制／归档继续使用平台现有模块；自动动作录像仍由 RAP 的原录像实现负责。

## 二、上层工具与同事改动

我们原来的 12 个工具保持：

| 类别 | 工具 |
| --- | --- |
| 能力与健康 | `toolset_health`、`robot_describe`、`robot_status` |
| 观测 | `robot_get_state`、`robot_get_obs` |
| 动作 | `execute_action`、`robot_get_action_status`、`execute_policy` |
| 环境 | `robot_env_describe`、`robot_env_state`、`robot_env_score` |
| 录像读取 | `robot_get_recording` |

同事新增 `robot_safe_stop`，组成 13 个机器人工具。原 10 个平台工具的细粒度授权仍保留，对外合成 `platform`、`motion`、`look`、`rap`、`pipeline` 五个入口；完整组合最多 18 个固定 wire 工具，实际工具还取决于 profile 和后端能力。DSH 本地工具不进入平台目录。

同事已实现的冻结名单、控制网关、持久动作去重、停止确认、观测／RTC／回放更新原样保留，不算作我们的新增优化。平台直接返回 MCP URL/header；不再生成 Harness 派生 preset。旧会话的 `platform-tools-*` 需要另行迁移连接配置。

## 三、本次已合入的 RAP 与 MCP 更新

| 更新 | 原来 | 现在 | 位置 |
| --- | --- | --- | --- |
| 单次动作时长 | 未填 steps 默认 10，路径超出即拒绝 | 新 Robot MCP 按能力声明显式使用 auto，完整执行原路径；关节／夹爪依据资产限速计算时长 | `rap_runtime/machine/robodojo`、`robot_mcp/agent_contract` |
| TCP 契约 | 原生 EEF | 根据夹指资产几何派生 grasp_center；适配层转回原生 EEF，旧字段不变 | `grasp_geometry.py`、`agent_actions.py` |
| 动作前规划 | 预览主要校验参数 | 新增可选 `Motion.PlanAction`，检查当前状态的可行路径，不运动、不录制 | RAP Runtime、adapter、三个协议快照 |
| 手臂／夹爪到位 | 夹爪受阻可能混入整体失败 | 分别报告 arm_reached、gripper_reached；不把闭合当成抓住，不把 commands_sent 当成到位 | RoboDojo engine／map |
| 静止观测 | 默认要求较新的缓存 | 后端声明后显式 accept_cached；真实采样时间、episode 和步数仍保留 | RAP Read、Robot MCP |
| 请求恢复引用 | 传输断开后难定位动作 | 发出前保存 request ID，接收时更新 action ID，状态查询可取回 | `rap_client.py` |
| 请求等待 | 外部 MCP 客户端可能 60 秒先超时 | 目录／连接信息给出底层最长等待＋30秒建议；客户端须应用该值 | bridge、System1 prepare |
| Robot MCP 回执 | 包含长文件列表、归档路径、哈希、规划搜索诊断 | 原回执归档，模型文本精简；图像、状态、误差、恢复 ID、完整标定保留 | `model_receipt.py` |
| 预览轨迹复用 | 执行重新规划 | 可选复用完全匹配当前状态的成功预览一次；状态改变即失效 | RoboDojo engine |
| 规划终点核验 | 规划器报告成功即进入执行 | 可选以原生物理模型 FK 检查终点，超出已有容差则运动前拒绝 | `plan_endpoint.py` |
| 空闲渲染 | 静止期间高频重复采图 | 可配置刷新间隔；不改动作采集、物理步长、速度或画质 | RoboDojo worker |
| 耗时定位 | 只看到整体工具耗时 | 分别记录规划、物理控制、渲染、采图、发布与录像 RPC，带父子阶段关系 | `timing.py`、engine、transport |

原平台 MCP 回执的精简来自早上的 `098d4db9`；同事已补图片载荷等处理。本次在此基础上增加 Robot MCP 的投影，不替换其原回执系统。规则／单位／坐标约定和显式录像查询仍一次返回完整，不要求二次查询才能执行任务。

仍保留整回合官方预算、不可达／碰撞拒绝及停止语义。没有替换 cuRobo、RRT fallback、碰撞范围、原生控制器或任务计分。新增协议字段为向后兼容扩展，RAP 仍为 v2；不是把另一条 RAP v3 或 v0.3.0 分支整体搬入。

## 四、启用开关

| 部署位置 | 设置 | 默认 |
| --- | --- | --- |
| 平台 | `CEREBELLUM_ROBOT_MODEL_RECEIPTS=compact` | full |
| RAP | `RAP_ROBODOJO_REUSE_PREVIEW_PLANS=1` | 关闭 |
| RAP | `RAP_ROBODOJO_VERIFY_PLAN_ENDPOINTS=1` | 关闭 |
| RAP | `RAP_ROBODOJO_IDLE_CAPTURE_INTERVAL_S=0.5` | 0.05 秒 |

TCP／自动时长由后端 Describe 声明、Robot MCP 协商；旧调用不填这些字段仍使用旧行为。客户端请求等待应取 prepare 返回的 `tool_call_timeout_ms`；XR-Harness 对应 `toolCallTimeoutMs`。该元数据不是权限字段、不是 MCP header，也不能自动替外部客户端设置超时。

## 五、已做但不在本平台提交中的部分

| 项目 | 所属位置／当前状态 |
| --- | --- |
| Astra Responses 增量续接 | XR-Harness `llm-pi-ai` 的 `feat/responses-http-continuation` 工作区；平台不复制实现 |
| 续接失效恢复 | 同一 Harness 插件识别网关包装的 previous_response_not_found，清除失效 ID 后交给原重试流程发送完整历史；不重放动作 |
| 图片附件说明精简 | Harness `imageHandleMode: compact`；仅省略文件操作说明，保留图像与历史 |
| JPEG 编码、历史图像裁剪消融 | 以前实验验证过；本次不再引入 6/9 张图片限制，当前使用完整保留历史 |
| Isaac 6.0.1／官方源码兼容层 | 原仿真部署已有；本次只记录依赖，不把环境、扩展缓存、权重或资产提交到平台 |
| 历史 reasoning 编辑与物理分支恢复 | 以前独立实验功能；不在这次原平台 RAP 兼容范围内 |
| API relay 和认证材料 | 不进入仓库；provider key 仍只留本机 |

本次提交仅能交付平台内代码及上述接入说明。不能仅拉取本分支就声称具备独立 Harness 插件或完整仿真依赖。

## 六、验证与边界

- RAP 全量：544 passed、1 skipped、12 个子测试通过；包含同事新增 RTC／Desktop 回归。
- 平台工具／网关／回执：191 passed，含连接超时元数据，以及真实 HTTP → 平台命令网关 → 假 RAP 的 TCP／自动时长／旧调用兼容检查。
- 前端工具栏及 API：17 passed；Vue/TypeScript 类型检查通过。
- Robot MCP 全量：200 passed、8 skipped、35 个子测试通过；3 个失败在同事未修改基线 `9cc8090d` 复现，分别是固定版本断言、旧图片快照缺尺寸、缺部署示例 YAML。未删测试掩盖失败。
- 独立 Harness 续接回归：24 passed；未计入平台测试，也未复制入本分支。

此前 18978 实例已执行过 85.9 秒运动，修复客户端超时后没有在 60 秒断开；最新实例第一条运动 26 步、约 22 秒，手臂到位，终点 FK 校验生效。它们不是整合分支的完整回合成功证据。预览缓存开关已验证单元条件，但此前实跑未主动调用预览，因此不能声称已测得规划复用的加速。

渲染降频只减少静止采图，不等于解决动作过程全部物理／渲染耗时。FK 检查能阻止错误终点，不能保证接触后的跟踪或抓取成功。新分支需另做平台到实际 RAP 的整回合验收，当前运行不会被本次推送重启或替换。
