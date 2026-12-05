# ExecuteActionChunk 暂停与继续

适用于提供 `SetActionPaused` 的 System0。平台串行推理及 RTC 执行均已接入；
Desktop RPC 和平台内置 motion 服务实现相同协议。

## 行为

- `/pause` 创建暂停哨兵。运动环每 10 ms 检查一次，并向当前 chunk 发送暂停请求。
- 执行线程停止推进插值序列，读取一次当前位置，发送双臂及夹爪保持目标。
  暂停期间持续发送固定双臂位置；夹爪保持目标只发送一次。
- `/resume` 撤销暂停哨兵。同一个 `ExecuteActionChunk` RPC 继续执行下一个尚未发送的插值指令，
  保留原 request_id、控制周期、插值结果和 `None` 的解析结果。不会重新推理或从 chunk 开头重跑。
- 推理期间暂停：允许当前推理完成，得到的 chunk 在第一条动作前进入暂停。
- 暂停期间仍持有动作锁，`GetState.busy=true`，其他动作返回 busy。
  暂停前或暂停期间预取的下一拍结果被丢弃，当前 chunk 完成后重新获取观测和推理。
- `SafeStop`、终止、接管或指令抢占会取消当前 chunk；此后继续按钮不能复活已取消的 chunk。

## 协议

`ExecuteActionChunkRequest.start_paused`（字段 11）可在第一条动作前暂停。

`SetActionPaused({request_id, paused}) → ActionPauseState`：

| 字段 | 含义 |
| --- | --- |
| `request_id` | 当前 ExecuteActionChunk 的请求 ID |
| `active` | 请求仍在执行；未知或已经结束的 ID 返回 false，不影响其他请求 |
| `pause_requested` | 执行端收到的期望暂停状态 |
| `paused` | 执行线程已发送保持目标；不代表机器人已经物理停稳 |
| `executed_steps` | 已下发的插值指令数，不是模型矩阵的行数，也不是物理到达步数 |

暂停 API 不获取动作锁，因此可与 ExecuteActionChunk 并发调用。重复设置同一状态幂等。
`/pause` HTTP 返回 `pending=true` 表示请求已受理，执行端确认见 SDK 的
`vla_action_chunk_paused` / `vla_action_chunk_resumed` 日志。

## 超时与边界

SDK 使用 `pause_check` 回调驱动暂停，`preempt_check` 仍具有更高优先级。
可暂停执行不使用固定 gRPC deadline，而由 SDK 累计非暂停时间，保留 `motion_timeout_s` 上限。
控制 RPC 出错、回调异常或执行超时会取消原 RPC 并检查执行端是否空闲，避免遗留悬挂动作。
服务进程退出或客户端连接取消会丢失当前 chunk；恢复不是跨进程持久化恢复。

这是软件保持。检测周期、网络、反馈读取、正在进行的 SDK 调用及控制器滤波会影响停稳时间，
不能保证零延迟或代替硬件急停；真机响应时间需要部署后实测。

新能力在 Describe 中声明为 `execution.action_chunk_pause_resume=true`，
标准能力名为 `arm.motion.pause`。SDK 用空 request_id 探测实时接口，不改变机器人状态。
旧 RPC / 未实现该接口的 ManaEnv 保留原有 cycle 边界暂停，运行日志标记 `pause_mode=cycle_boundary`。
本次不修改 ManaEnv。

## 自动化验证

`motion/tests/test_action_pause.py` 覆盖插值位置续跑、首步前暂停、None 解析保持、
停止/取消优先、请求隔离、重复暂停、长控制周期唤醒及保持失败。

`robot/tests/test_action_pause_sdk.py` 通过真实回环 gRPC 和 Mock 硬件覆盖 SDK 触发暂停/继续、
长暂停排除超时、主动超时取消、回调/控制 RPC 失败清理及旧服务探测。
同一文件也运行平台真实 `motion_loop.main()` 的串行与 RTC 循环，使用实际暂停哨兵和 Mock 模型，
验证按钮哨兵到 SDK 再到执行端的完整链路。
设置 `CEREBELLUM_MOTION_ROOT` 可对平台 motion 或 Desktop RPC 源码运行同一套测试。

2026-09-18 本地验证：motion 328 通过、1 跳过；SDK 90 通过；Desktop RPC 定向回归 29 通过；
Desktop RPC 下 SDK/平台集成 9 通过；bindings 231 通过；能力及 CLI 启动检查 11 通过。
接管回归 82 通过、2 项主臂跟随设置测试失败；相同失败已在修改前的基线代码中复现。
这些运动测试来自 Mock 硬件。2026-09-18 16:05（UTC+8）已部署至 Desktop：
Client 镜像为 `xr-cerebellum/client:chunk-pause-20260918-394f6b24`，
RPC 镜像为 `xr/agent-control-rpc:chunk-pause-20260918-f2d32666`。
两套候选镜像的隔离测试通过；线上已确认暂停能力、服务健康和三路图像正常，
并核对了 Client 与 RPC 关键源码的哈希。线上验收未执行真实运动，尚无真机停稳时间测量。
