# RoboDojo 原生适配器

[English](README.md) | 中文

此适配器接入官方 RoboDojo 仿真。按目标主机选择 [Isaac 5.1 单 worker 容器部署](deploy/README.zh.md)或 [Isaac 6.1 原生部署](docs/isaac61.md)，核对原生源码和 RAP 启动参数。

`adapter.py` / `profiles.py` 对接固定官方 RoboDojo；`engine.py` / `worker.py` / `transport.py` 管理原生 owner。几何、夹爪、媒体、录像各有模块；`extensions/` 和 `isaac61/` 是局部扩展/overlay，不改共享上游。`policy.py` 维护原生 plan/track 映射。

## 操作入口

- `python -m rap.adapters.robodojo.tools.probe --help`：默认只读；`--exercise` 会 reset、运动和录像。
- `python -m rap.adapters.robodojo.tools.verify_public_model --help`：明确隔离工程实例的验证，非通用设备探针。
- `python -m rap.adapters.robodojo.tools.verify_camera_group --help`：三相机同帧/空间检查。
- `python -m rap.adapters.robodojo.tools.dual_arm_demo --help`：双臂动作流示例，属于控制。

[单 worker 镜像及 Compose](deploy/README.zh.md)、[Isaac 6.1](docs/isaac61.md)。

加载到夹爪行程标定时，RAP 自动发布读写一致的物理开度契约，并处理原生预压与关节映射。旧客户端可用 `--no-normalized-gripper` 选择原生命令契约。发现和绑定遵循 [RAP 适配器通用开发规范](../../../docs/adapter-compatibility.md)。
环境目录声明 `scene_switch_mode=hot`：通过已有环境 reset 在同一 owner 进程切换任务，
重新装载场景并生成新 episode。`seed_selection` 表示选择官方已保存布局的索引，不是任意随机种子。
平台应提供任务选择和手动重置；手动重置能力不要求每次 Action 运行前自动重置，也不等同关节回位。
`environment.description` 的 `reset_options` 声明回合预算：`step_limit` 设置新回合的原生动作控制步上限，
`disable_step_limit=true` 取消该上限；两者互斥。未传时恢复所选任务的官方预算。
重置选项在 `environment.reset` 创建的新回合生效。未结束的回合可通过 `simulation.set_episode_budget`
直接调整，调用时须携带当前 `expected_episode_id`，自定义上限必须大于已执行步数。已结束的回合须开启
新回合才能使用新的上限。两种方式都保留任务的成功和失败条件。
`environment.state` 的 `native_step_limit` 是任务默认值，`step_limit` 是本回合实际值；
原生控制步、物理步和应用模型 cycle 不是同一单位。自定义预算不能与录像帧恢复混用。

环境重置并稳定后，RoboDojo 将两臂的实测关节角记录为本回合的 `state.home_reference`。从录像帧恢复时，先记录起始姿态，再重放到指定帧。平台按 `move_joints` 的声明执行[通用关节归位](../../../docs/adapter-compatibility.md#shared-home)，保持同一场景和回合。worker 在驱动前校验回合 ID。此关节路径的碰撞检查声明为 `false`。

必须重新 Describe；旧原生命令归一化与实测开度不同，不能互换。当前 worker 另提供实际臂基座、
虚拟双臂装配参考系及 EE/TCP 空间声明，来源和适配边界见[公共模型](../../../docs/public-model.md)。

末端 `track` 使用原生 IK。Isaac 6.1 从 cuRobo 的候选解中选择最接近参考关节的合法分支，
保留已执行分支作为下一次求解的种子，并复用完全相同的目标。若最近分支违反原生约束，
整批动作在推进仿真前拒绝。RAP 每个物理子步更新参考关节，速度上限为各关节资产上限与
0.8 rad/s 中的较小值，参考加速度上限为 2 rad/s²。动作预算仍按原生控制步计数，
默认 `track` 每个目标推进一个控制步。选择 `completion=target_reached` 时，双臂按原生控制步追踪当前目标，到达声明容差后切换下一行，每行最多等待 0.4 秒仿真时间。跟踪误差连续超限或到期未到位时，当前 Write 失败。

Describe 健康状态读取共享帧环中的轻量元数据，不排队调用像素 IPC；检查实际捕获时间和控制进程。
CPU 媒体进程使用单线程 OpenCV/BLAS，避免占用上百线程。帧环头是私有跨进程格式，升级时须将
同一实例的 control/state/record/preview 子进程一起重启，不能混用不同版本；原始帧和源时间保持。

`simulation.clock` 提供自本回合初始化后完成的原生物理步数、物理 dt 和两者乘积，
通过 `recording_clock` 语义供应用录制计时。它不是请求倍率、模型 cycle 数或墙钟估算；
空闲、推理、只读与暂停不会推进物理世界。时钟读取使用共享帧环的轻量元数据，不搬像素。
`simulation.recording_frame` 从同一次 owner 捕获提供三路 JPEG、双臂实测状态、几何与仿真时钟，
供平台按仿真步存档和生成视频。相同物理步复用原捕获身份与时间，连续订阅不重复发送同一图像组；
游标检查只读共享计数，不搬像素，避免空闲录像流堵塞机械臂状态链路。跳过的帧须报告，不插帧伪造。
WHEP 只作独立预览，其接收时间不是图像曝光的仿真时钟。此实例未声明 `set_time_scale`，
时钟可用于实测仿真/墙钟差异，不代表提供任意加速倍率设置。

WHEP 实例的逐相机 `rgb` 使用独立 `rgb-media/v1` 有损契约：Read 返回 JPEG，连续观测可消费已声明的
WHEP，避免把三路无损 PNG 连续传到应用端占满链路。`cam.rgb` 仍返回同次采集的原始 PNG 集合；
无 WHEP 配置的旧逐相机 PNG 契约不变。声明预览有损，不将 H.264 帧伪装为无损 RGB。

完整逐文件职责见[仓库目录](../../../docs/repository-layout.md)。新增同款实例复用实现，站点配置保持私密；按[只读部署流程](../../../docs/onboarding/deploy-existing.md)核对原生依赖和实际验证范围。

此版本官方 ARX-X5 布局的正前相机输出 640 × 480。RAP 保留原图和对应标定。WHEP 每次曝光最多发送一帧，每秒最多 30 帧。物理时钟暂停时，每 0.4 秒重新采集一次，供观测读取和新加入的预览使用。测量执行速度时，在同一回合内读取两次 `simulation.clock.simulation_time_s`，用仿真时间差除以单调时钟的真实耗时。
