# RAP MAP 枚举（v3，2026-11-13）

跨机型的参考能力、目录边界及 `*` 强烈推荐项见 [能力总表](capabilities.md)，Agent 接入流程见 [注册技能](../SKILL.md)。本页保留机型枚举与历史快照说明，不代替公共能力参考或实时 Describe。

本文回答两个问题：**v3 的 RAP MAP 里现在有哪些实体/能力**，以及**主从是否在声明里定义**。
2026-11-14 的逐实体/逐能力完整快照及真实验证范围见
the adapter documentation。下表是提供方功能概览，
不能代表每个实例都提供所有能力；例如 Franka 单臂、UR 无夹爪/相机。
声明标准以 [设备形态与命名](device-forms.md) 为准；本页是当前代码的枚举摘要，不替代逐台
`Describe`。历史 v2 快照里的 `left`/`right`/`master_*` 不是 v3 模板。

## 1. 结论

- **RAP 不声明主从。** 没有任何 v3 适配器把 `master`/`slave` 写进 `instance_id`、能力名或能力契约。
- 硬件端只声明：实体种类（`arm`/`gripper`/`camera`/…）、`semantics.side`、`semantics.class`
  （硬件类别，如 `haptic`/`follower`）、能力与读写性。
- 应用端决定本次运行谁当主、谁当从。两台完全相同的中性双臂机可以任意一台当主、另一台当从；
  单臂机允许单 side 配对。平台按 `side` 集合 + 能力计算，不再按角色或名字筛选。
- Desktop 的 `class=haptic`/`follower` 是**物理硬件类别**，只帮助应用做默认分配，不锁定角色。
- 统一 MAP 的公共能力仍按 URI + digest 复用；`side`/`class`/`mount` 只作为实例参数或设备语义，
  不写进共享 body。

## 2. 实体形态

```text
robot
└── arm                    type=group（有臂的机型必须有且只有一个）
    ├── arm1               type=arm       semantics.side=left
    │   ├── gripper1       type=gripper   semantics.side=left
    │   └── <joint…>       type=joint     原生关节名（硬件事实）
    ├── arm2               type=arm       semantics.side=right
    └── …（Desktop 另含 arm3/arm4，class=haptic）
cam / camera.*             type=camera / camera_group
joystick1/2                type=joystick  semantics.side/handle
axis1/2                    type=axis      semantics.side（Mock）
environment/base/waist/lift/head           按机型实际声明
```

## 3. 各提供方当前枚举

| 提供方 | 臂 | 夹爪 | 相机 | 主要能力 |
|---|---|---|---|---|
| X2Real official / native | `arm1`/`arm2` | `gripper1`/`gripper2` | `camera.front`、`camera.wrist1`/`wrist2` | `state`、`move_eef`、`move_joints`、`set_gripper_position`、`return_home`、`rgb`、`depth`、`rgb_stream`、`camera_geometry` |
| RoboDojo | `arm1`/`arm2` | `gripper1`/`gripper2` | `camera.front`、`camera.wrist1`/`wrist2` | `state`、`move_eef`、`move_joints`、`set_gripper_position`、`rgb`、`depth`、`rgb_stream`、`camera_geometry`、`cam.rgb` |
| Desktop | `arm1`/`arm2`（follower）、`arm3`/`arm4`（haptic） | 夹爪能力挂在 follower 臂 | `camera.front`、`camera.wrist1`/`wrist2` | follower：`state`、`follow_trajectory`、`set_gripper_position`、`return_home`、`calibrate_gripper_zero`；haptic：`state`、`follow_trajectory`、`hand_guiding`、`return_home`；`joystick1/2.input` |
| EX002 | `arm1`/`arm2` | `gripper1`/`gripper2` | `camera.front`、`camera.chassis`、`camera.wrist1`/`wrist2` | 臂 `state`/`move_eef`/`move_joints`；`waist`/`lift`/`head` 状态与关节动作；`base` 里程计/平移/旋转；`rgb`/`depth`/`rgb_stream` |
| RoboVerse | 外部 binding 的 group id（如 `robot`/`joints`） | 由 binding 声明 | 由 binding 声明 | `state`、`joint_command`/`move_joints`、`move_eef`、`effort`、`home`、相机与几何；无 side 命名 |
| Mock | — | — | `camera` | `axis1`/`axis2` 的 `state`/`set_position`，合成 `rgb` |

EX002 的关节节点保留原生 ROS 关节名（如 `left_arm_joint1`）；它是**硬件事实标识**，不是能力别名，
也不参与臂/夹爪/相机的角色选择。

## 4. 主从如何在应用侧工作

1. 从 `Describe` 读取每台设备的 `type`、`semantics.side`、`semantics.class` 和能力集合。
2. 用户在平台选择本次的 master/slave 槽位（或使用默认：haptic→master、follower/中性→slave）。
3. 用同一套 side 集合分别计算 master 需求与 slave 需求；缺项只在"该 side 没有该能力"时出现。
4. 选择逻辑不得读取 `instance_id` 中的 `left`/`right`/`master`/`slave`，也不得以能力语义里的
   `arm_role` 为键。平台实现见 `xr-cerebellum` 的 `rap_arm_mapping.role_caps` 与
   `rap_transport.arm_identity`。

## 5. 目录（map-catalog.json）说明

`rap/debug/data/map-catalog.json` 是**固定版本快照**，不随工作树自动重建：

- `*-v2` 条目保留历史 `instance_id`，只用于兼容读取与对照；不是新机型模板。
- 目录投影已移除应用角色 `arm_role`；角色不属于设备/能力声明。
- `robodojo-v3` / `mock-audio-v3` 是最近一次采集的快照；当前代码的声明规范以本文和
  `docs/device-forms.md` 为准，重新采集后目录才会更新。
