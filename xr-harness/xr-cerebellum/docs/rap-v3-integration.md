# RAP v3 与平台的当前集成

当前平台只连接独立、固定版本的 RAP v3 Runtime，不包含其硬件实现。部署与升级见 [DEPLOY.md](../DEPLOY.md)，能力与机型注册规则来自 RAP 仓库的总表和技能。

- 应用侧 `cerebellum_robot.rap_connection.Connection` 协商并调用 Describe / Write / Read，保留 request_id、sequence、Binding pin、单位、时序和取消语义。
- 平台内部的 v2 兼容消息和 `native_wire` IPC 信封仍用于现有执行链路；客户端协议快照不是 Runtime 实现。
- 旧 v2 服务的兼容读取只在明确的协议回退条件下使用。网络、认证及原生错误不降级成成功。
- v3 RTC、原生完成反馈、共享观测、录像与任务控制由当前代码和对应测试验证，不能从旧说明中的“不支持”结论推断当前能力。

原平台内 RAP v2 源码快照已删除，旧 Desktop Mock 脚本已退役。少量历史集成测试仅在显式指定外部旧版本 checkout 时启用；当前系统不从兼容源码部署设备。

## 客户端协议更新

只从明确固定的外部 RAP checkout 同步客户端协议，不复制服务端：

```sh
python cerebellum/robot/scripts/sync_rap_proto.py /path/to/pinned/rap-runtime --v3
```

工具接受当前 `rap/protocol/` 布局及明确指定的旧 `src/rap/protocol/` checkout，核对协议 package；不能把 v3 覆盖进 v2 兼容命名空间。

# 仿真录制计时（2026-11-16）

平台从 RAP state 能力的 `semantics.recording_clock` 发现计时源：`kind=simulation`、
`unit=s`、`time_field`、`epoch_field`。X2Real 的 clock/v2 提供同一次原生读取的
`simulation_time_s = physics_step × physics_dt_s` 和 `episode_id`；`simulated_s`
只属于单段动作的 pacing 窗口，不得用于整轮任务计时。

录制开始前经常驻观测池取得原点，运行期间从该池消费独立游标；状态接口只读内存。
停止后、运动 admission 释放前，最多等待 750 ms 取得最终时钟边界，不能在异步收尾时
读取下一轮任务的计数。等待推理和没有物理推进的暂停不走时；变速不修改物理步长。
非零原点、任务启动时的回合重置、执行中的 epoch 变化及计数倒退分别处理。
时钟不可信时显式标记 unavailable，不用墙钟或目标倍率估算。真机计时保持绿色，
仿真计时为蓝色，时钟不可用显示 `--:--`。

新包保留 `recording_clock.json` 和原生读数日志 `recording_clock.jsonl`，
`duration_s`/`time_basis=simulation` 与顶部录制计时同源，另外保存 `wall_duration_s`
及原始 Unix 时间。回看可显示该位置最近的原生时钟读数。旧包没有这些证据时保持原轴。
没有原生曝光能力的旧机器仍声明 wall 视频轴，读数接收时间不能用来反推曝光。

X2Real 的 `simulation.recording_frame` 通过常驻观测池提供原子帧组：三相机原始 JPEG、
实测状态、实际应用动作与同一原生物理步/episode。录像只归档不同物理步，保留原始墙钟、
capture_id 与全部 JPEG，不从 WHEP 猜曝光；VFR 视频 PTS、数据集状态/动作和回放共用
原生仿真轴。最后一个零长度端点仅保留于原始数据，不人为延长 MP4。推理等待和暂停
没有物理推进时不产生重复曝光。reset 不同 epoch 的样本保留但明确排除，不拼接时钟。

`native_exposure.json` 报告独立曝光数量、缺口、最大仿真间隔及是否完整 30 仿真 fps。
采集跟不上时显式报告缺帧，按真实时间戳播放已有样本；不插入假曝光或假报 16×。
原生视频编码失败不能退回墙钟 CFR。标准 bag 的图像、实测状态及原生动作证据使用相同
仿真相对时间，并在 `/cerebellum/native_exposure` 保留完整原始帧组元数据。应用日志只按
最近实测仿真时钟定位，其原始时间保留于 JSON，不能冒充物理事件精确时间。
网页预览保持独立 WHEP，不等待三相机同步，不随录制启停重启。

独立录制只是一种采集方式，设备唯一来源是 System0 从端。开始时解析并冻结当前
设备与 binding；原生上下文的“下次任务默认设备”不能覆盖它。兼容的 `machine_id`
参数只可校验当前选择，指定其他设备返回 `system0_target_mismatch`。录制进行中切换
System0 不会偷换该包的数据源，停止仍按会话绑定处理，下一次开始再使用新设备。

### 原生视频故障后的恢复

共享观测源在 WHEP 启动或持续接收失败时仍可回退到 RAP Read；回退不再永久锁定传输。
每 30 秒释放该源的 RAP 读取与配额后重试声明的 WHEP 源，阻塞的连续读取也受此期限约束。
切换保留原始采集时间，重新建立相机 generation，不并行打开第二个上游所有者。
回退图像仍须通过正常的新鲜度检查；旧图不会因本机刚收到而被标为新采集。
