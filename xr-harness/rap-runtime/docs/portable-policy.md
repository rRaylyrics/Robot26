# 同一份 policy 切换执行后端

RAP 服务入口现在为 RoboDojo、X2Real、Desktop 和 EX002 增加公共机械臂组。
对外仍是 Describe / Write / Read。`ArmGroup` 在适配层组合原生驱动，不增加 RPC、调度器或客户端方法。
这是可移植 TCP waypoint policy 的实现；不是对旧 RoboDojo 专属代码或关节数组的自动兼容。

```text
robot
├── arm                         逻辑设备组，无物理坐标系
│   ├── state                   双臂聚合反馈
│   ├── move_eef                配置标定后才注册的公共双臂能力
│   ├── arm1 / arm2       follower 臂及其能力、关节、夹爪（Desktop 的从臂）
│   └── arm3 / arm4       仅 Desktop：haptic 主手；公共 policy 不控制主手
├── cam                         原有聚合 rgb / rgb_stream 与实际相机
└── base / waist / lift / head  仅实际具有这些设备的 EX002
environment                     有环境服务时与 robot 并列
```

组与成员使用 member_of；相机安装仍使用 mounted_on 和现有坐标声明。
节点 URL 增加 arm 路径段，原生 instance_id、能力名、控制资源与字段不改名。
EX002 的三路视频与图像字节能力不同；cam.rgb 只聚合实际可读的相机，不虚构腕部 RGB。
关节写仍是原生能力：6 轴 RoboDojo、X2Real 与 7 轴 EX002 不能复用同一个关节向量，Desktop 当前也没有公共关节位置写入。

## 公共能力

`Read(arm.state)` 返回一个 Sample：

```json
{
  "calibrated": true,
  "task_frame": "workcell",
  "arms": {
    "left": {
      "pose": [0.4, 0.1, 0.3, 0, 0, 0, 1],
      "reference_frame": "workcell",
      "tcp_frame": "arm.left.tcp",
      "T_reference_tcp": [[1,0,0,0.4],[0,1,0,0.1],[0,0,1,0.3],[0,0,0,1]],
      "native_reference_frame": "left_arm_neutral",
      "T_native_reported": [[1,0,0,0.4],[0,1,0,0.1],[0,0,1,0.3],[0,0,0,1]],
      "target": {"instance_id": "left", "capability": "state"},
      "native": {"end_pose": [0.4, 0.1, 0.3, 0, 0, 0, 1]},
      "timestamp_unix_ns": "1794384000000000000",
      "clock_id": "x2real:unix",
      "timestamp_source": "host",
      "native_frame": "left_arm_neutral"
    },
    "right": {"...": "同一结构"}
  },
  "skew_ms": 0,
  "freshness": {"basis": "wall_age", "validated_at_unix_ns": "1794384000000000000"}
}
```

未配置标定时仍返回双臂 native 状态，calibrated=false，不提供公共 pose。
一次组 Read 对原生后端只调用一次；与同批次单臂 Read 去重。
要求两臂同源时钟、时间戳不晚于服务当前时间、偏差不超过 100 ms；不声称硬件同步。
公共组契约区分两种有效性：一般数据要求采样年龄不超过 500 ms；X2Real step-driven 仿真等待指令时
不会推进物理，也不会刷新捕获时间，此时必须向原生后台确认 motion_ready 且 episode_id / simulation_step
与快照完全一致。回合变化、步号变化或不就绪均拒绝，不用发动作刷新时间戳。
`freshness.basis=current_step` 时，组 Sample 时间戳是核验时间、timestamp_source 为 step_validated，
Read.max_age_ms 约束的是核验年龄；arms 内各自 timestamp_unix_ns 始终保留原始捕获时间。
一般采样仍使用 basis=wall_age 和原始组采样时间。坐标声明与必填 cmd_frame 使契约升为 v3，旧 v1/v2 pin 不能用于新调用。

`Write(arm.move_eef)` 一条消息包含两个臂：

```json
{
  "cmd_frame": "workcell",
  "arms": {
    "left": {"pose": [0.4, 0.1, 0.3, 0, 0, 0, 1]},
    "right": {"pose": [0.4, -0.1, 0.3, 0, 0, 0, 1]}
  },
  "completion": "target_reached"
}
```

pose 是 `cmd_frame` 下的目标 TCP 位姿，XYZ 米、四元数 XYZW。
两臂必须同时给出；保持另一臂时，policy 明确读取并保留其 TCP 目标。
先验证两个目标、转换参数和原生 schema，再一次性调用原生双目标执行器。
组能力不能与原生运动目标混在一个批次；声明占用实际两臂及其已有夹爪资源。

- `commands_sent`：原生执行调用已完成，不保证 TCP 到位；反馈保留 native_result 的原生完成类型与细节。
- `target_reached`：原生执行完成后，检查新鲜反馈，两个 TCP 的位置误差均不超过 0.01 m、旋转角误差均不超过 0.1 rad；未到位返回失败，不重试、不重新发动作。
- target_reached 只判定两臂 TCP，不代表夹爪到位、夹住物体或任务成功。
- 组能力不开放 pause；直接 cancel 原 Write，仍等待原生 stop 和录像收尾。request_id 去重沿用原执行器。
- 整段 Write 继续使用原来的动作与录像生命周期。执行路径、碰撞覆盖、可达空间和控制周期由原生后端决定；公共契约不承诺相同伺服速率。

可选 `arms.left/right.gripper` 为经过标定的开度比例（0 闭合、1 张开），不是米或力。
命令端与反馈端分别配置端点，避免把 RoboDojo 原生命令归一化、物理反馈和真机驱动弧度混为一谈。
省略时保持原生夹爪命令。没有夹爪标定、或 EX002 缺少原生夹爪 writer 时，带夹爪的整个批次在动作前拒绝。

## World、相机、TCP 和 cmd_frame

Policy 主要使用场景参考系、各路相机光学系和左右工具 TCP。`cmd_frame` 是选择参考系的字段，
不是额外的坐标系；`tcp_frame` 是该动作控制的工具坐标系，来自 Describe 中 `binding.spatial.tcp_frames`。
每路相机和每个工具有独立身份，`cam` / `arm` 组节点没有物理坐标系。

Describe 顶层 `frames` 列出已声明坐标系，`transforms` 给出静态矩阵或动态来源的 capability + field。
动态矩阵通过对应 Read 获取，保留时间戳；Describe 不把某一刻的腕部位姿当作永久标定。
`binding.spatial.cmd_frames` 列出与部署任务系连通的名称。名称取自实际后端和标定，不能假设两个服务的同名 world 物理重合。

统一采用右手系、米、行优先 4×4 矩阵与列向量：`T_A_B` 把 B 中的坐标转换到 A。

```text
T_task_tcp_target = T_task_cmd × T_cmd_tcp_target
P_native_command = inverse(A) × T_task_tcp_target × inverse(B)
```

例如 RoboDojo 的 `cmd_frame="cam_left_wrist_optical"` 使用腕部相机轴表达两个目标；
`cmd_frame="arm.left.tcp"` 使用执行前左 TCP 的位置和朝向表达两个目标。
后一种情况下左目标 `[0.01,0,0,0,0,0,1]` 表示沿执行前左 TCP 的 X 轴前进 1 cm、保持其朝向；
右目标也在同一个左 TCP 参考系表达，不会自动解释成右 TCP 自身的增量。

RAP 在每批实际执行前解析最新有效变换并冻结本批目标，完成检查也对这个冻结目标进行比较。
排队前验证不会缓存成执行时的变换。未知名称、无标定路径、无效矩阵、过期或不同步的动态源拒绝整批。
这是一次参考系解析，不是跟随移动坐标系的连续伺服，也不支持按历史 RGB 时间戳回查变换。
Write 结果携带 `cmd_frame`、`reference_frame`、`frame_resolution` 和 `resolved_goals`，可核对实际转换。

RoboDojo 复用已加载资产的三路相机安装标定和动态臂状态；其他后端只有已声明且经过标定的连接可用。
需要补充安装标定时，可在 policy config 的可选 `frames` 列表增加新框架：

```json
{"frames": [{"name":"cam.head", "parent":"workcell", "owner":"camera.head",
             "pose":[0.2,0,0.8,0,0,0,1]}]}
```

上述数值仅示意，owner 必须是实际设备 ID，pose 必须是实测 `T_parent_name`。
静态相机挂在静态参考系；腕部相机挂在经过标定的动态工具系。缺少外参时不会自动补单位矩阵。
内部 base、neutral、reported 等帧用于原生转换，policy 无须依赖它们。
Test Tool 从 Describe 生成 cmd_frame 选项；Read 当前状态会一起填入双臂 pose 和它们的参考系，保留原有夹爪参数。

## 部署绑定与标定

先从现有后端只读导出模板：

```bash
python tools/policy_config_template.py --address HOST:PORT \
  --platform robodojo --output /tmp/robodojo-policy.json
```

模板中的变换为 null，不能直接启动。完成真实标定后运行：

```bash
rap --adapter robodojo --policy-config /path/robodojo-policy.json ...
```

每个后端配置 version、platform、task_frame、calibration_id、arms 和 execution。
每侧 arms 包含 native_signature、task_from_native、reported_to_tcp；变换也用 XYZ/XYZW 七元素表示。
转换公式：

```text
T_task_tcp = A × P_native_reported × B
A = task_from_native
B = reported_to_tcp
P_native_command = inverse(A) × T_task_tcp × inverse(B)
```

这里 P_native_reported 是原生 end_pose 的位姿矩阵。B 不一定只是工具平移：
X2Real 的姿态是 R_current × inverse(R_home)，位置是机械臂基座轴下相对 home 的位移，
因此 B 必须包含 home 旋转及 TCP 偏移，A 包含任务系到原生参考轴/原点的关系。
不能将原生 arm_neutral 直接当作世界系，也不能仅凭同名 end_pose 假定是抓取中心。
Desktop 应结合实际 native_pose_contract 校准；EX002 以 base_link 和 link7 为原生参考；RoboDojo 已返回抓取 TCP。
单位变换仅在明确的原生适配器内发生，不从输入长度或数值大小推断。

native_signature 固定了该侧原生读写能力的完整 definition。声明变化时启动失败，要求重新审核标定。
Describe 中 binding 参数公布校准及执行配置，计入 binding_digest；公共契约正文及 digest 四平台一致。
变换与安装参数由部署者提供，软件无法仅凭非空 calibration_id 证明物理标定正确。
换工具、重新定义 home、移动机器人基座或重置了参考坐标后必须检查并更新标定；移动底盘期间不能沿用静态 workcell 绑定。

execution 配置固定平台执行参数，policy 不携带平台分支：

| 后端 | execution | 原生路径 |
|---|---|---|
| RoboDojo | mode=plan 或 track | 双目标 move_eef；track 保留一步原生语义 |
| X2Real | steps=1..1000 | 原生双臂 ExecuteActionChunk，保持该目标指定 ticks |
| Desktop | control_dt_s、interpolation | 双从臂 follow_trajectory，XYZ/XYZW 转 XYZ/RPY，主臂不动 |
| EX002 | duration_s=0.1..60 | 双臂 IK 全部完成后一次 FollowJointTrajectory |

不统一仿真 reset、任务成功评分、底盘导航或厂商专属功能。这些能力必须由 policy 单独发现和处理。

## 同一个 code-as-policy 示例

[portable_dual_arm_policy.py](../tools/portable_dual_arm_policy.py) 固定公共契约 digest，
先 Describe 校验，再 Read 公共 TCP，计算两个 TCP 沿任务系 X 的小位移，最后 Write 并打印 feedback。
只切换地址，代码不变；例子不调用任何 environment/reset，也没有平台 if/else。

```bash
# 默认只生成目标，不发动作。
python tools/portable_dual_arm_policy.py --address SIM_HOST:PORT
python tools/portable_dual_arm_policy.py --address DESKTOP_HOST:PORT

# 配置和验收完成后，显式执行。Ctrl-C 取消原 Write。
python tools/portable_dual_arm_policy.py --address HOST:PORT --execute --dx 0.005
```

这是新公共契约下的 policy。旧代码若写死 left.move_joints、environment_world、RoboDojo 归一化夹爪或仿真任务评分，
需要先改写这些依赖；不能在换地址时偷偷换单位、截断 7 轴或忽略不支持的目标。

四平台自动测试使用实际 RAP RPC、四个平台适配器和替代物理 I/O 的假驱动；不等于真机动作验收。
另已在 RoboDojo 与 X2Real 原生仿真完成同一 policy 的双臂 5 mm 位移、反向移动和直接取消 Write，
范围、实测误差、时间戳修复及恢复状态见 the adapter documentation。
本次没有连接 Desktop2 ROS 容器、执行 EX002 探针、上传 EX002 源码、切换控制器或发送真机动作。
