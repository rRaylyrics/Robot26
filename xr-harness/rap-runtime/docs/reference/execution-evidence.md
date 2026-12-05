# Execution evidence: X2Real and RoboVerse

This page defines the shared evidence shape for action results and observations.
It is a schema/provenance contract, not a claim that a native run has happened.

## Action result fields

Both engines report these flat fields in the action result `Struct` when the
source actually produced them:

| Field | Meaning |
|---|---|
| `executed_steps` | Step count confirmed as applied by the backend. |
| `confirmed_executed_steps` | Lower bound already confirmed; never reduced by a later unknown interval. |
| `may_have_executed` | `false` only when preflight proves no target/physics was applied; otherwise `true`. |
| `execution_state` | `idle`, `partial`, or `unknown` (see below). |
| `first_command_unix_ms` | First command actually consumed by the native step, host Unix ms. |
| `last_command_unix_ms` | Last command actually consumed by the native step, host Unix ms. |
| `published_steps` | `OperationStatus` progress from `context.report_published`, a confirmed lower bound through the controller; not a lease or request count. |
| `command_clock_id` | `host:<socket.gethostname()>:unix` for the worker host. |
| `command_time_source` | `native_env_step_completed` for X2Real post-step sampling. |
| `completion` | `running`, `target_reached`, `timeout`, `episode_terminal`, `episode_success`, or `failed` as applicable. |
| `error` / `stop_error` | Failure detail; cleanup detail when hold/stop also failed. |

`first_command_unix_ms` and `last_command_unix_ms` are not receipt time, stream
lease time, or a `Read` dispatch time. They are sampled after the native step
that consumed the command. Missing fields are unknown; consumers must not
default them to zero or align them by assumption.

## Clock identity and time sources

- Host Unix measurements may use `host:<socket.gethostname()>:unix`. Native simulation clocks have their own declared clock/epoch; a shared host does not make different clock domains interchangeable.
- Same-host clock identity is **not** proof of cross-host synchronization. Two
  hosts may use the same syntax with different clocks.
- `time_source` distinguishes provenance:
  - `native_env_step_completed`: sampled after the native physics step consumed
    the command (X2Real command window).
  - `post_reset_measurement`: state/RGB captured after reset, before the first
    action.
  - `cached_snapshot`: the preserved timestamp of the last captured state/RGB.
  - `read_dispatch`: a `Read`-time descriptor (for example an RGB stream URL),
    not a new camera frame.
  - `unknown`: the source did not expose a trustworthy provenance.
- Cached frame/state timestamps and their `clock_id`/`timestamp_source` are preserved through reads and preview. A cache getter supplied to the media bridge must not render, step physics, restamp or consume a frame. A separately declared RGB acquisition Read may render according to its backend contract; it is not a cache getter or permission to advance physics. A stream URL descriptor may use `read_dispatch` because it is not a frame.
- Worker source/runtime identity, if exposed, is separate metadata from the
  clock; do not derive it from the clock or fabricate an unknown instance id.

## Partial / unknown / idle

- `idle`: preflight failed or was rejected before any target was applied; no
  command window is claimed.
- `partial`: at least one step is confirmed and a known applied window exists,
  but the action did not finish; `confirmed_executed_steps` is the lower bound.
- `unknown`: a tick may have been applied or its response was lost, so zero
  cannot be claimed; retain any previously confirmed lower bound.
- An error is fail-closed: no automatic retry. The caller can query the original
  operation result. Cancellation remains cancellation only when cleanup (hold)
  succeeds; cleanup failure is reported.

## Public mapping boundary

In this repository the public transport is `WriteEvent { type, operation }`;
`OperationStatus.result` is a `Struct` holding the fields above, and
`published_steps` / `published_unix_ms` / `observation_unix_ms` are separate
`OperationStatus` fields (`rap/protocol/rap.proto`, `rap/runtime.py`).
There is no public `ActionEvent` message in this tree (the old one was removed).
Any external SDK/platform `ActionEvent` adapter must map from that
`WriteEvent`/`OperationStatus.result` surface and is not verified here; this
page does not claim a live runtime event.

Schematic example only (illustrative, not a native run):

```json
{
  "executed_steps": 2,
  "confirmed_executed_steps": 2,
  "may_have_executed": true,
  "execution_state": "partial",
  "first_command_unix_ms": 1760000000000,
  "last_command_unix_ms": 1760000000066,
  "command_clock_id": "host:<worker-hostname>:unix",
  "command_time_source": "native_env_step_completed",
  "completion": "failed",
  "error": "capture failed"
}
```

Attach native JSON only for the exact source, binding and run actually verified. Historical G/native plans are not current readiness; fake/loopback tests remain development regression only.

## Units, limits and convergence

Use the selected capability's schema and Binding for every quantity. Hinge joints may use radians and prismatic joints metres; Cartesian units, quaternion order, reference frame and gripper representation remain contract-specific. Do not infer them from model names or vector length. Native SDK/asset metadata supplies real limits; RAP does not add guessed velocity, displacement, duration or workspace caps. Declared convergence tolerances describe completion, not controller safety limits.

## 修改流式执行、RTC 时再核对

公共实现入口是 `rap/runtime.py`、`rap/execution.py` 与后端执行器。

- 区分模型行周期、命令周期、原生控制周期、物理子步和墙钟耗时；不能通过丢行、增大物理 dt、少算步骤或提前返回成功制造吞吐。
- dense RTC 的 row-zero anchor 不发送，overlap 按实际已发布游标计算；保留 origin 的命令边界，实际原生装载后才发 chunk_loaded。hold 不算新命令；取消在原生执行边界检查，替换保持时间相位。
- 按当前实体、side、资源、binding 和最短可消费周期协商同步组/整数插值；不依赖旧主从实体名。流已固定来源和 digest 时可复用该流描述，新流重新读取；不能跳过 rebind 校验。
- 暂停/断连/超时后保留部分或未知结果和已确认下界；先确认停止与清理边界，再做恢复/变速，不重放未知动作。

## 修改仿真、观测或媒体时再核对

原生调用遵守对应 owner；后台编码只处理 owner 复制、同步完成的独立数据和冻结元数据，退出先 drain 再关闭资源。缓存分清 episode/epoch、binding、读取选项和实际画质，保留源时间/帧身份，不能拿普通缓存当停止完成证据。

预览、模型取帧、录像分别核验画质/时钟/完成条件；新采集、编码发送和浏览器解码帧率是不同指标。媒体地址或短样本吞吐不证明连续原生录像或任务成功；媒体故障不重试机械动作。

世界倍率只控制墙钟 pacing，不改物理 dt、decimation、碰撞/solver 或命令行数。真实测量实际模拟秒/墙钟秒；初始化/重载、空闲自检和用户任务不能混为同一工作负载。

平台的模型路由、checkpoint 转换、网页和共享观测池由平台维护。RAP 提供真实设备/能力、原生 ABI、时间与执行证据；需要平台调整时验证跨仓契约，不把某个 UI 或模型策略写进公共 Runtime。
