# VLA 与 RAP 能力协商

平台以模型输入/输出契约与当前 RAP Describe 做协商，不按厂商、机型或连接 ID 放行。
`/config` 和 `/system0` 的 `vla_compatibility` 保留所有模型的结果；可选择列表仍只包含可执行模型。
`verification=declaration_only` 表示声明匹配，不代表推理、运动或任务效果已经通过。

每个结果包含模型所需视角、状态表示、位姿参考、动作维度，设备声明的驱动方式，以及转换步骤或拒绝原因。
切换设备后，平台先匹配当前服务连接的兼容协议配置。继承的默认设置可以回落到同一 Action 模型来源下已配置的兼容连接，界面会显示实际选中的连接。明确指定服务连接的运行请求只在该连接内匹配。契约检查在预留和发送动作之前完成。

## 控制方式与转换边界

关节空间和末端空间是一组分类；绝对目标和增量目标是另一组分类；位置、速度和力矩也是不同控制层。
`follow_trajectory` 是带时序的一组目标，不是独立于这些空间的第三种物理驱动。

| 转换 | 算法 / 当前实现 | 必要依据 |
| --- | --- | --- |
| XYZW 四元数 ↔ XYZ 欧拉角 | 平台现有旋转转换 | 旋转约定、坐标系与单位一致 |
| 模型原生夹爪 ↔ 设备归一化开合 | 开闭端点线性转换，反馈不截断 | 模型源端标定、设备输入/反馈的独立范围；超限策略显式声明 |
| init-EE ↔ 执行坐标 | 使用同次采集的 SDK reset 参考 | 设备显式支持该参考；当前位姿、URDF 零位和回位结果不能替代它 |
| 关节位置 → 末端位姿 | Pinocchio FK 计算后端 | SHA256 绑定的 URDF、关节顺序、基座、工具 frame、关节限位 |
| 末端位姿 → 关节位置 | Pinocchio 雅可比 / SE(3) 对数 / 阻尼最小二乘 IK | 上述模型、当前关节 seed、位置和速度限位、收敛预算；可能无解或只得到局部解 |
| 位置目标 ↔ 力矩控制 | 不作为数据格式转换支持 | 需要动力学、执行器与接触模型、闭环控制器及对应的执行能力 |

设备原生末端驱动优先于平台重复做 IK。不能因为安装了 IK 库，就把仅有关节接口的设备自动放进末端 VLA 列表。
还需要验证完整的模型输入状态转换、输出命令路径、时间约束、碰撞约束和设备 binding。
单臂也不能通过填零、复制、丢掉另一臂来冒充双臂 14 维接口。

## 开源计算后端

当前可选后端为 [Pinocchio](https://github.com/stack-of-tasks/pinocchio) 3.9.0，BSD-2-Clause。
IK 使用其 [CLIK 算法文档](https://gepettoweb.laas.fr/doc/stack-of-tasks/pinocchio/master/doxygen-html/md_doc_b_examples_d_inverse_kinematics.html)
中的 SE(3) 误差与雅可比计算，并增加限位、回溯、时间/迭代预算和轨迹整批验证。
本实现拒绝浮动基座、非标量/连续关节；不声明碰撞检测或全局 IK 保证。
[Pink](https://github.com/pink-kinematics/pink) 与 [Mink](https://github.com/kevinzakka/mink)
可用于进一步的约束差分 IK，但没有被冒充成当前已经接入的后端。

安装 `xr-cerebellum-robot[kinematics]`。Pinocchio 3.9 wheel 的 urdfdom/tinyxml2 ABI 依赖也有版本约束。
可用 `CEREBELLUM_KINEMATICS_PYTHON` 指向独立 Python 环境，避免改变视频/模型运行环境的依赖。

`POST /kinematics/convert` 是纯计算接口，不连接机器人、不预留控制权、不发送 Write：

```json
{
  "operation": "forward",
  "model": {
    "urdf": "<robot ...>...</robot>",
    "sha256": "URDF UTF-8 字节的 SHA256",
    "joint_names": ["joint1", "joint2"],
    "base_frame": "base_link",
    "tool_frame": "tool0"
  },
  "input": {"joints": [0.1, 0.2]}
}
```

其他 operation：`inverse`（`pose=xyz+xyzw`、`seed`），
`inverse_trajectory`（`poses`、`seed`、`command_dt_s`）。输出保留模型身份，`motion_executed=false`。
URDF 文本、关节数、队列、子进程与运行时间均有界；不可达或轨迹速度超限时不返回部分命令。
只有可移植模型与设备绑定完整后，这些计算才能进入自动动作路径；当前 R5/G 的 USD 资产身份不等于一个已绑定的 URDF 计算模型。

## R5 / G 的实际区别

两者都声明双臂末端轨迹。当前 `2606-g-init-ee` 要求同次采集的 init-EE reset 参考与模型原生夹爪标定。
G 声明支持该参考；R5 的 `policy_init_ee_pose_supported=false`，因此拒绝并解释 `reset_reference_missing`。
未注明坐标/夹爪契约的旧 `2606` 在归一化目标设备上返回 `model_units_undeclared`。
通用 IK 不能补出这些模型参考，也不能证明 G checkpoint 在 R5 上的任务效果。

验证必须分别记录：声明矩阵、计算算法测试、实际模型推理、仿真/真机动作、RTC、录制和任务结果。
