# Cerebellum 目标级任务 API

调用方通过 HTTPS 提交自然语言目标。Cerebellum 在目标 RAP 设备的共享相机观测上执行一次 VLM 规划。执行模式使用平台的 Action 模型、Link Watcher、RAP 控制权和停止确认。Monitor 可按配置独立开启。

## 接入设备

平台管理员先在 System0 注册设备，也可以从受信网络调用 `POST /system0/configure` 提交 `id` 和 `motion_addr`。平台读取 RAP `Describe`。接入验收还应确认实际相机帧与机器人状态。执行配置要求设备动作契约与所选 Action 模型兼容，并已验收停止能力。

- 使用平台提供的机器，获取该设备的 `profile_id` 与调用凭证即可。
- 使用自有机器，在设备侧运行 RAP，并通过专网或受控隧道保证 Cerebellum 可访问它的 `host:port`。平台根据登记的能力拉取相机和状态，并在执行模式下通过 RAP 下发动作。
- 任务入口只接受对应 profile 已登记的执行端地址。相机、状态和动作流均由 RAP 提供。

## 配置服务

设置平台进程环境变量 `CEREBELLUM_AGENT_RUN_PROFILES`，指向站点私有 JSON 文件。进程首次访问时加载配置。未设置时接口返回 404。

```json
{
  "profiles": {
    "bench": {
      "system0_id": "registered-device-id",
      "token_env": "BENCH_AGENT_TOKEN",
      "planner": {
        "base_url": "https://planner.example/v1",
        "model": "vision-model",
        "api_key_env": "BENCH_PLANNER_KEY"
      },
      "vla_backend": "registered-action-model-id",
      "cycles": 50,
      "watcher": {
        "base_url": "https://watcher.example/v1",
        "model": "watcher-model",
        "api_key_env": "BENCH_WATCHER_KEY"
      },
      "correction": true
    }
  }
}
```

- `system0_id` 对应平台登记的执行设备。每个 profile 使用独立 Bearer token，建议生成至少 32 字节的随机值。token 与模型密钥从环境读取。公网通过 HTTPS 只发布任务 API 路径。
- 省略 `vla_backend` 和 `watcher` 即为只规划配置。提供两者后可执行，执行预算由 `cycles` 限制。
- VLM 网关默认开启推理、且推理会占用输出预算时，可在 `planner` 中设置 `"thinking": false`。该选项适用于支持 DeepSeek `thinking` 或 SGLang `chat_template_kwargs.thinking` 的网关。省略时使用网关默认行为。
- 可选 `monitor` 与 `watcher` 使用同一配置格式。启用 `correction` 时使用 Link 原生纠偏，每步最多一次。默认关闭。

## 提交任务

`POST /api/v1/agent-runs` 接收以下 JSON 字段。

| 字段 | 含义 |
| --- | --- |
| `goal` | 1–500 字符的自然语言目标。首版适用于可视觉验证的桌面物体操作。 |
| `profile_id` | 与 Bearer token 匹配的执行配置。 |
| `mode` | `plan_only` 生成计划，`execute` 生成计划并提交执行。 |
| `rap_address` | 推荐提供。填该 profile 在 System0 登记的 `host:port`，例如 `rap-bench.internal:50055`。省略时沿用原规则，profile 对应设备须为当前选中的 System0。 |
| `rtc` | 可选 JSON 布尔值。调用方可用 `true` 请求开启或用 `false` 关闭本次执行的 RTC。省略时沿用平台默认值。只规划时该参数不影响规划。 |

```sh
curl -X POST https://robot.example/api/v1/agent-runs \
  -H "Authorization: Bearer $BENCH_AGENT_TOKEN" \
  -H "Idempotency-Key: benchmark-cup-001" \
  -H "Content-Type: application/json" \
  -d '{
    "goal": "把红杯放到托盘上",
    "profile_id": "bench",
    "mode": "execute",
    "rap_address": "rap-bench.internal:50055",
    "rtc": true
  }'
```

成功受理返回 **HTTP 202**、`run_id` 和 `status_url`。同一 profile 用相同的 `Idempotency-Key` 和请求重试，返回同一个 ID。修改目标、模式、地址或 `rtc` 后复用旧 key 返回 409。只规划请用 `mode: "plan_only"`。从只规划切换到执行时用新的 key 提交，服务按届时的场景重新规划。

### 连接复用和切换

带 `rap_address` 时，设备绑定随 run 生效。已有健康的共享 RGB 连接和已知设备能力时，直接复用并进入 `planning`。需要建立连接或重新发现能力时，状态先是 `connecting`，等到拿到新鲜观测后进入 `planning`。状态查询会返回 `device_connection`（`reused` 或 `prepared`）及 `device_prepare_ms`，后者包含取得首份可用观测的时间。

平台控制台的保存选机保持原设定。执行沿用现有单运动任务闸门，其他运行或遥操占用时，本次任务返回拒绝原因。发车前还会核对目标登记、设备绑定和场景。仿真须准备活跃 episode。配置了发车前重置的设备可用 `plan_only`，执行要求场景与规划输入一致。

## 查询和停止

```sh
curl "https://robot.example/api/v1/agent-runs/$RUN_ID" \
  -H "Authorization: Bearer $BENCH_AGENT_TOKEN"

curl "https://robot.example/api/v1/agent-runs/$RUN_ID/events?limit=100" \
  -H "Authorization: Bearer $BENCH_AGENT_TOKEN"

curl -X POST "https://robot.example/api/v1/agent-runs/$RUN_ID/stop" \
  -H "Authorization: Bearer $BENCH_AGENT_TOKEN"
```

| 接口 | 返回 |
| --- | --- |
| `GET /api/v1/agent-runs/<run_id>` | 阶段、计划或失败原因。执行中另含原生当前步骤和已确认事实。 |
| `GET /api/v1/agent-runs/<run_id>/events` | 最近的连接、规划、运行、Watcher 和 Monitor 事件。 |
| `POST /api/v1/agent-runs/<run_id>/stop` | 连接或规划中可取消任务。已开始执行时按 run 请求停止，设备确认后才返回 `stop_confirmed: true`。 |

只规划成功为 `planned`。执行任务可能经过 `queued`、`connecting`、`planning`、`submitting`、`starting`，启动证据到达后为 `running`。终态包括 `succeeded`、`failed`、`incomplete`、`cancelled`、`stopped`、`interrupted`。若出现 `startup_unconfirmed`、`submission_unknown` 或 `stop_unconfirmed`，继续按同一 run 查询状态。

显式指定 `rtc` 的执行任务受理后即可查询 `rtc_requested`。使用平台默认值的执行任务进入 `submitting` 时返回该字段。`rtc_effective` 在原生运行写入启动模式后返回布尔值，此前为 `null`。如果请求开启但设备或 Action 模型不支持，原生运行继续执行，`rtc_effective` 为 `false`。

| 错误 | 说明 |
| --- | --- |
| `invalid_rap_address`（HTTP 400） | 使用登记的 `host:port` 格式。 |
| `invalid_rtc`（HTTP 400） | `rtc` 应为 JSON 布尔值 `true` 或 `false`。 |
| `rap_address_not_authorized`（HTTP 403） | 地址未登记到该 profile 的执行设备。 |
| `target_changed` | 任务准备期间，登记的设备连接或运行身份发生变化。任务结束，详情在状态查询的 `error`。 |
| `source_unavailable` / `observation_unavailable` | 无法发现设备或取得新鲜观测。任务结束，详情在状态查询的 `error`。 |
| `planner_truncated` | VLM 耗尽单次规划输出预算。本轮结束，可核对规划模型的推理配置。 |
| `device_busy` | 平台执行槽仍被占用。任务结束，详情在状态查询的 `error`。 |

计划步骤包含 `instruction`、`success_condition` 与 `effect`。Link 使用当前步骤的验收条件和先前完成收据产生的事实。纠偏时按原生纠偏目标判定。最终成功需有完成判定和所有步骤的完成收据。API 持久化规划状态与幂等记录。平台重启后，已提交的运行从原生记录恢复查询。

衣物目标按任务要求和现场画面识别衣物、分组、目的地和折形。分类验收看对应衣物是否稳定放在正确分组，折叠验收看释放后的可见折形。计划需要在堆叠遮住折形前核实单件结果。初始画面缺少决定必要分支的信息时，规划器返回 `scene_not_ready`。此入口只进行一次目标规划，运行中的修订使用原生纠偏配置。
