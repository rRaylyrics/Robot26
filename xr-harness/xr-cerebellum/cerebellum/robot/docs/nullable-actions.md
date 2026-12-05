# ExecuteActionChunk 的 None 目标

Python SDK 和 MCP 动作矩阵支持 `None` / JSON `null`，调用方不需要先 `GetState` 再把未修改的通道填回矩阵。此扩展作用于现有 14 维双臂末端动作，不改变列顺序、单位或控制范围。

```python
# 仅修改左夹爪目标；现有布局中第 7 列为左夹爪。
row = [None] * 14
row[6] = 0.5

result = robot.execute_action_chunk(
    [row],
    control_dt_s=0.02,
    interpolation=1,
    interpolation_mode="linear",
)
```

## 保持规则

| 值 | 语义 |
| --- | --- |
| 数值 | 当前维度的新目标，`0` 也是实际目标值 |
| 第一行的 `None` | 使用 System0 在本次动作块开始执行时取得的状态，作为该维度的初始保持目标 |
| 后续行的 `None` | 沿用本动作块中该维度上一行已经解析的目标 |

System0 持有动作互斥锁后使用执行起始状态解析矩阵。一个动作块内不根据每次反馈重新填充 `None`，也不由客户端把旧状态填回。新的动作块重新使用其执行起始状态；它不会继承前一个动作块可能已经过时的目标。

例如某维度在动作块开始时为 `0.05`，输入 `[None, 0.10, None, 0.12, None]`，执行目标为 `[0.05, 0.10, 0.10, 0.12, 0.12]`。

`None` 表示保持动作空间中的目标分量，不表示关闭电机、释放控制权或对机械关节加锁。插值、工作空间、步长和停止检查仍使用原执行器。完全由 `None` 构成的动作块也是保持动作，不等同于 `SafeStop`。

## SDK、MCP 与协议

- Python：`RobotRpc.execute_action_chunk(actions: Iterable[Sequence[float | None]])`。
- MCP：`robot_execute_action_chunk` 的矩阵接受 JSON `null`；预览保留 `null`，不读取机器人状态。现有 `confirm_motion` 约定保持。
- 支持端通过 `Adapter.Describe.action` 声明 `nullable_values=true`、`none_policy=hold_previous_target_in_chunk`、`none_initial=execution_start_state`。
- 数值矩阵继续使用原有 `steps` 字段；包含 `None` 的矩阵由 SDK 编码为新的 `nullable_steps` 字段，调用方无需处理掩码或编码。
- 新字段编号为 **10**，避开独立 Desktop RPC 已使用的 `desktop_compat=9`。
- 每个 `ActionValue` 必须明确设置 `value` 或 `hold=true`。未设置、`hold=false`、同时提供新旧两种矩阵、错误维数和非有限数值均被拒绝。
- 含空值的请求不携带旧 `steps` 的占位矩阵。旧 RPC 忽略新字段后会按空动作块拒绝，SDK 不会自动读状态补齐或降级为零值动作。

接口扩展需要 SDK 与对应 System0 RPC 一起升级。未声明支持的后端继续使用完整数值矩阵；本次没有修改 ManaEnv 实现。

## 验证范围

离线测试覆盖：只改夹爪而保持两臂、块内目标继承、首行与全空矩阵保持、零值与空值区分、跨块重新取起始状态、保持 roll 不触发等价角翻转、非法输入、忙碌互斥、取消、幂等、旧服务拒绝新格式、MCP 预览及 SDK 到 mock RPC 的真实序列化链路。

这项改动只增加 `ExecuteActionChunk` 的空值支持；现有回零、遥操、跟随等入口尚未因此合并。真机部署和真机动作验收不包含在本次离线验证中。
