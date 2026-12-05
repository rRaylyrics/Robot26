# 模型位姿、夹爪与所选执行端

模型的 14 维向量只说明两臂各七个数，不说明原点、旋转组合顺序、工具点或夹爪单位。
配置前核对模型部署契约和所选从端的实际 RAP Describe；WebSocket 能连、推理返回数组都不是动作适配验收。

新 RAP opening 契约统一读写 [0,1]、0 闭合/1 张开；原生 drive、预压与非线性解算留在设备绑定。
模型适配器再把该开度转换为所选 G/H 模型的范围，预测做逆转换。型号只用安装/资产声明的
`gripper_model` 或 `opening_mapping.tool_type` 等真实事实；G/H 冲突明确拒绝，不从数值范围猜。
旧 rad/native 契约继续按原声明兼容，不把同名 `gripper` 字段直接当标准开度。

提供标准 `spatial_reference` 的 RAP 使用同次采样的 `T_reference_body` 和完整 `T_eef_tcp`，
按声明的 `model_body_frame`、state/command 工具点转换，支持带旋转的工具安装。矩阵必须是有限刚体变换。
旧 X2Real `policy_reference` 留在兼容路径。RoboDojo 的 `robot_base` 是明确声明的虚拟双臂装配参考系，
左右臂实际基座另行提供；它不是 Quanta 训练坐标的标定证据。转换往返、仿真动作和策略抓取效果分别验收。

## WALL API 的本体 EE 与 RAP 世界 TCP

公共 API 输入/输出为本体坐标的绝对 EE 位姿。RAP 的世界坐标 `end_pose` 与命令使用的夹持中心 TCP 是不同量；不能原样透传，也不能只变换夹爪。

平台保留同一状态快照内的 RAP 本体参考、工具偏移和 episode。在声明充分时，输入按逆本体变换从世界 EE 转到本体 EE，输出按本体变换及旋转后的工具偏移转成 RAP 命令 TCP；四元数用 XYZW，模型线包用 XYZ RPY。转换依据来自 RAP Read 的 `policy_reference.root_world` 和 `tcp_offset_local_m`，不读取运行时内部模块或厂商 SDK。原始测量与模型坐标分别保留，不能覆盖原始数据冒充同一参考。

验收至少核对静止观测的往返：以观测 EE 构造等价模型目标，准备出的机器人目标应与同次 RAP `tcp_pose` 一致，夹爪应回到同一归一化开度。再检查多行方向、旋转、左右臂、实际工具点和运行中绑定失效；API 返回成功不能代替这些检查。缺少本体/工具参考时拒绝执行，episode 或参考改变后旧预测不能继续使用。

## EX001 SDK reset 相对位姿

支持该语义的执行端在同次状态采集中提供 `policy_state`、`policy_pose_reference=init_ee_pose`，
同时保留原始 world `end_pose`、`tcp_pose` 和源时间戳。内部 ArmState 的 additive 字段 9/10
将这份状态穿过 resident IPC；不能在推理时另读一份“最新”缓存拼到旧图像/状态上。
`gripper_native` 与归一化 policy 开度是两份不同数据。

模型配置显式声明：

```json
{
  "profile": {
    "pose_reference": "init_ee_pose",
    "gripper_convention": "normalized_01"
  }
}
```

此例只适用于模型实际使用 0 闭合、1 张开的归一化夹爪。模型训练使用另一套原生夹爪物理值时，
填写 `gripper_convention: native` 并显式携带 checkpoint 的源标定：

```json
{
  "profile": {
    "pose_reference": "init_ee_pose",
    "gripper_convention": "native",
    "gripper_calibration": {
      "encoding": "linear_opening",
      "direction": "positive_opens",
      "arms": [
        {"closed": -0.90884, "open": 0.89613},
        {"closed": -0.67916, "open": 0.7063}
      ]
    }
  }
}
```

以上数值仅是一个经标定的检查点的 `normalizer_action.pth`
`min.gripper-G` / `delta.gripper-G` 反归一化端点（每臂 `closed=min`，`open=min+delta`），
**不是** Desktop 的 `gripper_range=[-0.1,4.0]`，也不是 G 的 `gripper_open=1.89`。
部署另一 checkpoint 时必须重新读取实际统计值并更新 profile，不能复制这个示例。
观测用同一 RAP Read 的 `gripper_native`（实测关节值）和 `gripper`（归一化反馈）
求取目标归一化开度，再映射到模型源标定；动作做逆映射到 G 的归一化开度。
`policy_state` 的夹爪维是命令空间，不作为实测反馈；缺失单位、原生反馈或源标定即拒绝。
不按输出数值猜单位、不截断预测、不拿设备指令范围冒充 checkpoint 统计量。
当前显式夹爪转换只随 `init_ee_pose` 使用；原有 native profile 保持其既有数据契约。

init-EE 不是普通刚体局部 frame：平移沿 robot root 轴加到 SDK reset home，
旋转按 relative * home 组合，再由 RAP adapter 转成原生 IK 所需的绝对目标。
平台传递每一行、`cmd_frame`、`control_dt_s`、插值和 completion，不把轨迹变成末行直达。
写前检查每个执行臂的声明；不支持该 frame 的设备不能被猜成支持，不会退回别的机器执行。
默认 `gripper_calibration.out_of_range=reject`：转换后开度越界仍由原生契约拒绝整批 Write。
对生成模型的有界夹爪解码，可在该 checkpoint 配置中显式声明 `out_of_range: saturate`：
按已声明的源端点映射后，把超出端点的夹爪目标饱和到闭合/张开端点。每次饱和在
`robot_rpc.jsonl` 的 `vla_gripper_saturation` 中保留源预测、未饱和转换值、目标值、行号与标定。
这是配置可见的输出策略，不修改观测、不裁剪位姿、不修改运行时 `[0,1]` 校验。
实测开度是关节反馈的线性比例，可能因物理超调略超出端点；模型观测按标定保留有限实测值，
不把动作指令的 `[0,1]` 范围用作观测有效性校验。非有限值和缺失单位仍拒绝。
2606 G 配置启用此策略以处理生成预测略超出 checkpoint MinMax 端点的情况；训练统计端点
不是机械硬限位，也不保证模型在新场景能完成任务。未配置此策略的模型继续保持严格拒绝。
运行的 `robot_rpc.jsonl` 对 V3 保留 `native_wire_event`：原始 WriteEvent、精确 request/sequence 关联、
行数和原生执行窗口。`commands_sent` 仍不是 `target_reached`，执行摘要不替代这份原始回执。

## 选择与刷新

从端决定模型的状态、图像、动作、停止和录制来源；主端只服务遥操。
`POST /system0/refresh {}` 重新发现当前执行端，不提升 input 为别的设备、不切换到 Desktop。
刷新后核对 `execution`、`motion_addr`、相机 URL 与运行时 identity，随后冻结新的 binding。
部署升级或 reset reference 改变后，重新观察；不能复用旧任务的模型 chunk。

实现入口：

- `cerebellum/robot/src/cerebellum_robot/vla_profile.py`：配置校验；
- `vla.py`：按明确 frame/unit 编码同源 policy 状态；
- `rap_transport.py`：原始状态与 policy 状态并行保留、按声明解析执行臂；
- `robot_rpc.py`：将模型 frame/unit 转换为当前执行端的明确 Write 输入；
- 外部 rap-runtime `policy_pose.py`、`trajectory.py`、`official_binding.py`：SDK reset reference 与逐行动作。

离线 helper 对照、合成 IPC 测试、原生仿真动作、真实设备和平台完整任务分别验收。
工程准备的通过数见统一实验报告；未知模型单位、未实测的视频或未确认的停止不能写成“跑通”。

## Models that return targets in the observation frame

A model whose absolute targets are expressed in the same frame as the input
observation can advertise `wallx.action-contract/v2` during the WebSocket
handshake. Use `pose_reference: observation` and provide the supported
`observation_references` in preference order. For example, with
`["init_ee_pose", "native"]`, Cerebellum uses the declared same-capture reset
reference when available and otherwise checks the device's native read/write
binding. The rest of the action layout and unit fields remain the same as v1.
Include `native_gripper_unit: rad` and explicitly calibrated model gripper
endpoints for the native route.

The native route requires a consistent reference frame and end-effector tool
for the addressed left and right arms, metre positions, XYZW feedback and
radian XYZ Euler trajectory input. Native gripper opening units, direction and
feedback endpoints must agree with the model calibration, and the trajectory
limits must cover the model range. The selected frame and declaration digest
are pinned through inference. A declaration mismatch, a missing reset
reference, or a missing native binding blocks that route. Fixed-frame v1 services keep
their fixed-frame contract. For a rolling upgrade, a v1 service can keep its
fixed `init_ee_pose` profile and include an `observation_contract` object
with `schema: xr.vla.observation-references/v1`, `observation_references`
starting with `init_ee_pose`, and `native_gripper_unit`. Older clients keep
using the original fixed reference.

对于在观测参考系下输出绝对目标的模型，握手可使用
`wallx.action-contract/v2`，以 `pose_reference: observation` 声明该语义，
并按优先级列出 `observation_references`。例如
`["init_ee_pose", "native"]` 优先使用 RAP 同次采集的复位参考，否则按
左右执行臂的 RAP 声明验证原生观测与默认轨迹。原生路径要求参考系和工具点一致，
位移使用米，状态使用 XYZW 四元数，轨迹使用弧度制 XYZ 欧拉角。
夹爪需声明 `native_gripper_unit: rad` 与开闭标定，且读写单位、方向和范围
满足标定。平台在推理阶段复核任务锁定的声明摘要和参考系。固定参考系的 v1
模型仍沿用其声明。
