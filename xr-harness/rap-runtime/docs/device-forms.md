# 设备形态与命名（强制规范）

设备 ID 是当前 Runtime 的路由。应用通过公开属性、关系和能力契约选择目标，选定后把 Describe 返回的 ID 原样回传。

## 1. 新适配器命名

| 规则 | 示例 |
|---|---|
| 单个实体用种类；同类多个实体用稳定序号 | `robot`、`arm1` / `arm2`、`gripper1` / `gripper2` |
| 沿用已有相机形态限定 | `camera.front`、`camera.wrist1`、`camera.chassis`；槽位由 `semantics.view` 声明 |
| 左右、硬件类别和安装位置放在属性中 | `semantics.side=left`、`class=haptic`、`mount=wrist` |
| 从树和类型化关系获取拓扑 | `parent_id`、`member_of`、`mounted_on`；夹爪和腕相机可以从属对应机械臂 |

新适配器避免创建 `left`、`master_left`、`camera.left_wrist` 等路由。序号只用于区分实体；调整配置列表顺序
或增加设备时保留旧编号。历史或外部接入的路由可能采用其他名字，已有路由变更按接口迁移处理，包含引用、
绑定及消费者的同步验收。来源身份用 `Device.identity`，分别保留真实硬件与仿真实例的来源和控制目标。

## 2. 应用使用的实例属性

`side` 的值为 `left` / `right`，`side_reference` 可声明方位基准。无明确侧别时省略，具有具体视角、方位
或拓扑需求的应用须把它列为筛选条件。没有方位需求的应用可以用设备类型、能力和显式选定的实例。
`class` 描述硬件类别，例如 Desktop 的 `haptic` 和 `follower`。`mount` 描述安装位置，
`view` 描述约定视角，例如 `left_wrist_view`。应用角色由本次应用绑定决定。

## 3. 双臂/多臂形态（强制）

任何声明了 `type=arm` 设备的 Description 必须有且只有一个臂组节点，臂是它的子节点：

```text
robot
└── arm                type=group   semantics={group_type:arm, physical_frame:false}
    ├── arm1           type=arm     semantics={side:left}
    │   └── gripper1   type=gripper semantics={side:left}
    └── arm2           type=arm     semantics={side:right}
        └── gripper2   type=gripper semantics={side:right}
```

Desktop 的四臂同样挂在同一个 `arm` 组下（`arm1`/`arm2` 为 follower，`arm3`/`arm4` 为 haptic）；
`class` 区分硬件类别。实现上**只有一处**构造该形态：`rap/adapters/common/device_forms.py:group_devices()`。
适配器的 describe 路径必须调用它；可选的 `ArmGroup` 校准策略会再调用一次，因此该函数是**幂等**的，
并对抢占保留 ID `arm` 的非规范设备 fail-closed。

## 4. side / class 能写在哪

```
side / class / mount / view 合法位置：
  1) 设备节点 semantics            ← 每实例，随树一起 Describe
  2) capability 的实例 parameters   ← 每实例，契约体之外的绑定
非法位置：
  capability 的 semantics 契约体    ← 会让同一 URI 的 body 随机型变化（单臂 vs 双臂）
  instance_id                       ← 把属性变成命名
```

原因：契约体按 URI + digest 复用（见 `rap/contracts.py`）。把 `side`、`mount`、`class`
这类每实例不同的值写进共享 body，会让同一 URI 出现不同 body，Catalogue 直接拒绝。成员关系由
`arm` 组节点表达，契约体只写常量（例如 `synchronous_targets: true`）。

## 5. 主从（master/slave）是应用分配，不是设备声明

台架上"主臂/从臂"来自**这次运行配了哪台机器、哪个槽位**，不是硬件能力。同一台双臂机器今天当主、
明天当从都是合法的；两台中性双臂机器可以一台当主、一台当从。因此：

```
RAP 只声明硬件事实：kind、side、class、关节/夹爪/相机能力、只读或可写
应用决定角色：本次把哪个 arm 放进 master 槽、哪个放进 slave 槽
```

v3 声明中不允许出现：

| 位置 | 违规示例 | 原因 |
|---|---|---|
| device instance_id | `master_left`、`slave_left` | 角色变成命名 |
| capability instance_id | `master_left.state` | 同上 |
| capability semantics | `arm_role="master"` | 角色写进共享能力契约，随机型变化 |
| MAP 目录 | 把 `arm_role` 当能力筛选键 | 下游只能按角色找能力，单臂/中性机被误判能力不足 |

`class=haptic` / `class=follower` 是**硬件类别**，允许出现在设备节点；应用仍可把任意中性臂
分配给任一角色。平台先查所需的 `side` 和能力，再按应用槽位绑定。

按应用当前功能匹配：

1. 从 Describe 取设备类型、实例属性、读写方向和能力定义。选择器只要求当前功能用到的属性。
   方位来自设备 `semantics.side` 或该能力的实例 `parameters.side`；两处都有值时须一致。
2. 按功能所需字段和实例属性匹配，应用显式角色绑定或所需的硬件类别。候选不唯一时要求显式选择。
   Desktop 的四臂使用同一算法，遥操输入/输出侧分别可用 `haptic` / `follower` 消解同侧多臂。
   普通双臂只有一个符合该侧条件的候选时，同一对机械臂可按所需读写能力承担任一应用角色。
3. 用各实例的实际调用路由、契约及绑定发起 RPC。夹爪优先查能力所绑定的节点及其所属臂，
   不拼接 ID。缺少必需语义、声明冲突和多个候选都应明确报告。

旧版平台桥接可以保留已知 aliases 及旧投影，但 v3 原生臂发现不从 `arm1`、`left`
或 `master_left` 推断方位和角色。适配器上线前用 [设备形态回归](../rap/tests/integration/test_device_forms.py)
检查分组、属性和规范命名，并检查真实 Describe 的能力路由。

## 6. 真机与仿真使用同一套声明

同形态的 Desktop、EX001 和 EX002 在仿真与真机中沿用相同的种类、属性和值域约定。
接口已对齐且属于同一公共契约的能力使用相同能力键与公共 URI/digest。实例 ID
可按相同的 `armN` 规则发布，本地编号无须跨 Runtime 相同。物理与仿真的
Runtime、来源身份、标定、资源、时钟与执行回执分别绑定。是否可互换取决于应用实际
使用的契约投影，详见[公共模型](public-model.md#应用按需匹配与替换)。
