# 相机与 TCP 坐标契约

沿用 `CapabilityDefinition.semantics`，不新增 RPC 或公共协议字段。

## Describe：静态标定

每路相机的 `camera_geometry` 能力，在 `definition.semantics.calibration` 返回：

| 字段 | 含义 |
|---|---|
| `optical_frame_id` | 相机光学坐标系名称，与 State 对应 |
| `width` / `height` | 原始图像尺寸 |
| `K` | 原始像素坐标对应的 3×3 内参矩阵 |
| `projection_model` | 当前支持 `pinhole` |
| `distortion_model` / `distortion_coefficients` | SDK 确认的畸变模型和系数；当前为 `none` / `[]` |
| `optical_frame_convention` | +X 右、+Y 下、+Z 前 |
| `mount.parent_frame` | 标定父帧；安装 link 与 TCP 之间只有启用的 USD 固定关节时为 `left.tcp` / `right.tcp`，否则使用原生安装路径；固定前视为 `environment_world` |
| `mount.link` | 腕部相机原始安装 link，保留资产溯源；固定关节链折叠不改变实际安装关系 |
| `mount.T_parent_camera` | 4×4 光学相机坐标到安装父帧的固定变换 |
| `position_unit` / `transform_convention` | 米；行优先矩阵，作用于列向量；`T_A_B` 从 B 到 A |

数据来自当前部署加载的相机 SDK 和 USD 安装 link；不使用对象真值，不填估计内参或固定经验偏移。Describe 不存储腕部相机的世界位姿。
这是启动时配置的标定契约；更换相机配置应重启该 Runtime 并重新 Describe。State 中同帧返回的实际内参仍保留，应用应使用与图像匹配的标定。

左右臂 `state.definition.semantics` 返回 `tcp_frame`、`eef_frame`、`eef_link`、`T_eef_tcp` 和 `tcp_geometry`。TCP 是固定抓取中心，原生末端帧是 `robot.ee_link_name`（当前 `link6`）。`tcp_geometry` 列出碰撞网格路径、两指局部接触面面积中心和闭合参考关节位，来源明确为 RAP 从官方 USD 推导；不是官方预命名帧、物体中心或接触检测结果。

推导方式：从配置声明的两个夹指移动关节读取 child link、关节轴与局部变换；选取各指碰撞网格朝内的最内侧平面，求面积加权中心；在有效物理闭合参考位换算到原生末端帧，取两点中点，方向沿用原生末端。读入/重置场景时计算一次，不随夹持物体时的接触偏移漂移。没有符合定义的几何时不填经验值。

`move_eef.target_pose` 与 `state.end_pose` 统一采用抓取 TCP。RAP 内部计算 `T_world_eef_target = T_world_tcp_target × inverse(T_eef_tcp)`，再交给官方规划器；到位误差也以抓取 TCP 衡量。调用者不能再次手动补同一个偏移。关节/VLA OpenPI 输入输出不变；EEF 模型必须明确匹配 `tool_reference=grasp_center`，旧的 link6 目标不能直接当作 TCP 目标。

抓取 TCP 不是指尖。`tcp_geometry.fingertip_extent` 给出从官方夹指碰撞顶点计算的最前端范围：`axis_tcp` 是前伸轴（本资产为 TCP +X），`offset_m` 是沿该轴相对 TCP 的距离，单位米；不是新 TCP，也不是世界 Z 的间隙。

每个 `contacts` 条目还包含 `collision_bounds_tcp_at_reference`（闭合参考位置时 TCP 系中的 min/max 包围盒）和 `opening_axis_tcp`。按实测夹指关节位置平移包围盒 `opening_axis_tcp × (q - reference_position_m)`，再用 `T_world_tcp` 转换八个角点，得到保守的世界系范围。必须结合姿态、开度与实际支撑面判断间隙；TCP 高于桌面不表示夹指未触桌。此次仅增加元数据，TCP 定义、EEF 转换和规划行为不变。

## State：实时几何

- 相机 `camera_geometry`：`T_world_camera`、`optical_frame_id`、`reference_frame`、同帧内参。
- 机械臂 `state`：`T_world_tcp`、`tcp_frame`，与其等价的 `end_pose`（XYZ/XYZW）；另有 `T_world_eef` / `eef_frame` / `eef_pose` 表示原生 link6。
- 两者共享 `episode_id`、`simulation_step`、`capture_id`；Sample 时间戳与 RGB 同一次采集。

同一个 Read 的 targets 应包含所需 RGB、camera_geometry 和机械臂 state。读取不推进物理；不要拼接不同采集的矩阵。

```text
T_cameraA_cameraB = inverse(T_world_cameraA) × T_world_cameraB
T_tcp_camera     = inverse(T_world_tcp) × T_world_camera
```

只存每个坐标系到共同世界系的变换，不保存所有两两组合。RGB 的 PNG 与标定保持原始尺寸；如应用缩放图像，需同步调整 K，外参不随图像缩放改变。

MCP 默认观测会读取 RGB、标定和状态，并返回同帧 `T_tcp_camera`；深度不暴露、不读取。MCP 的缩略图内参位于 `visual_feedback.frames[].camera_geometry`，原始标定在 samples 中。

坐标换算不等于 2D 到 3D 定位：无深度时，RGB 像素与内参只确定空间射线；还需要多视角几何或已知平面/物体几何来确定距离。TCP 是工具的固定几何抓取参考点，不是当前物体的真实接触点或抓取成功证明。

## 相机组与 head 坐标

`cam` 是逻辑分组，没有物理 frame，不定义 `T_world_cam` 或 `cam.state`。三路相机的物理安装关系仍来自各自 calibration.mount；树的 parent_id 不参与矩阵连乘。

head 若指前视 `camera.front`（原生 `cam_head`），通用公式是：

```text
T_head_wrist = inverse(T_world_head) × T_world_wrist
```

当 `mount.parent_frame == left.tcp/right.tcp` 时，可用对应 arm state 和固定安装外参推导：

```text
T_head_wrist = inverse(T_world_head) × T_world_tcp × T_tcp_wrist
```

当前前视相机固定于 environment_world 时，`T_world_head` 可从其 Describe mount 取得；若 head 可动，则还需 head 的实时位姿。若腕部相机未刚性固定于 TCP（例如安装在有独立转动关节的 link），不能仅靠 TCP state 推导，应直接读取其 camera_geometry 或对应安装 link 的运动学状态。

保留每路 camera_geometry 提供同快照的真实渲染器外参、内参与 capture_id；不把所有两两变换重复存进组 state。需要与 `cam.rgb` 配对时，在同一次 Read 中请求它们。详见 [相机组](camera-group.md)。
