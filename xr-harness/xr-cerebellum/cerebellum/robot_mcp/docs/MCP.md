> This guide describes the retained legacy CerebellumMotion configuration (`mcp.legacy.yaml`). For the default RAP gateway see [RAP.md](RAP.md).

# MCP 部署

## 启动

```bash
bash ./start_mcp.sh                 # stdio
bash ./start_mcp.sh streamable-http # HTTP :8000/mcp
```

启动脚本优先使用 `conda enpire`，否则创建 `.venv`。它只安装和启动
`robot_toolset_mcp`，不再安装独立 Python client 或 `robotctl`。

## 配置

```yaml
mcp:
  transport: streamable-http
  host: 127.0.0.1
  port: 8000
  artifact_dir: /tmp/robot_toolset_mcp
  log_path: /tmp/robot_toolset_mcp/mcp_calls.jsonl
  policy_dir: policies

services:
  sam3: 192.0.2.69:50051
  object_pose: 192.0.2.69:50052
  grasp: 192.0.2.69:50053
  robocontrol: 192.0.2.10:50054
  collision: 192.0.2.69:50055
  plan:
    base_url: https://planner.example.com
    api_key_env: WALLX_VLM_API_KEY
    model: example-wallx-vlm
    timeout_s: 120
    allowed_image_roots:
      - /tmp/robot_toolset_mcp
    max_concurrency: 1
    max_pending: 4
    log_input_images: true
    log_image_dir: /tmp/robot_toolset_mcp/plan_query_inputs
```

机器人 RPC 无 API key、无控制 lease。MCP 不需要密钥文件。VLM 的
`OPENAI_API_KEY` 与机器人 RPC 无关，仍按 VLM 服务配置使用。
机器人控制 stub 固定同步自
`alansong/robocontrol_rpc/dev_alan_desktop@42cd66a`，其核心 proto 与
`dev_alan_robodojo@e5e5976c` 一致。当前 RPC 已删除 Replay
和 CameraPointToAction，MCP 不注册这些失效接口，也不修改机器人端代码。

## Desktop / RoboDojo 能力发现

`robot_describe()` 返回测试平台使用的同一份 System0 descriptor：接口、能力、
动作格式、坐标系、插值限制、相机与视频地址。`robot_status()` 返回场景和媒体状态；
`robot_get_video_streams()` 返回视频路径、WHEP 端口和实际在线状态。

`robot_get_obs(rgb_only=false)` 保存三路 RGB 及可用深度。
`rgb_only=true` 跳过深度请求；无深度时返回 `depth_available=false`、空 `depth_path`
和空 `depth_dtype`，不会产生伪造深度图。损坏的非空深度和上游观测错误仍报错。
`run_vla` 仅采集 RGB，自动视角采集也全部经由机器人 RPC。

回合重置由平台直接调用 RAP Env.Reset，MCP 不提供该工具。
RoboDojo 不支持 `SetGrippers`、`ReturnHome` 和厂商录制；这些调用在发送对应 RPC
之前检查 descriptor 并报出不支持的接口。独立夹爪控制若确有需要，可由调用者显式构造
该仿真支持的 14D 动作。

`mcp.execution.control_dt_s` 或 `ROBOT_TOOLSET_CONTROL_DT_S` 配置周期（秒）。
默认 0 表示 Desktop 服务端默认值；声明 `max_action_interpolation=0` 的后端自动
使用 0.05 s（20 Hz），RoboDojo 示例也显式设为 0.05。
`mcp.execution.vla_desktop_compat` 默认 false；true 是仅供 Desktop 的明确配置选项，
会使用 RPC 的 legacy streaming 模式并跳过部分运动保护，RoboDojo 会拒绝此配置。

## 健康检查与 SAM3

- `toolset_health()`：默认检查 SAM3、Pose、Grasp、Robot 和 Collision；只检查机器人时传
  `services=["robot"]`，不再单独提供 `robot_health`。
- `object_segment(image_path, prompt, all_matches=false, confidence_threshold=0.5)`：
  默认返回最佳 SAM3 实例；`all_matches=true` 返回全部实例。输出统一为
  `found/count/prompt/instances`，每个实例包含检测框、分数和本地 mask artifact。

原 `object_detect` 和 `object_segment_all` 已合并到 `object_segment`。

## 碰撞检测

`collision_check(states=None, visualize=false)` 是唯一的碰撞工具：不传
`states` 时读取当前双臂关节状态；传一个状态时检查该构型；传多个状态时按顺序检查
关节轨迹，并在第一个碰撞点停止。每个状态包含 `left_arm` 和/或 `right_arm`，每臂
必须是 6 个弧度制关节值，也可带 `left_gripper`、`right_gripper`。左右臂字段决定
MoveIt group。`visualize=true` 会把检查内容发布给 RViz，但不会控制真机。

MoveIt 模型是独立配置，必须与目标机器人相符；不能将 Desktop 碰撞模型用于
RoboDojo 并据此推断仿真姿态安全。返回 `valid=false` 是检查成功但姿态无效。

该工具只接受关节空间输入。`execute_action` 的 14D 输入是双臂笛卡尔 TCP 目标；在
没有 IK 将其转换为关节轨迹之前，不能声称已经过可靠的碰撞检测。

## Plan

`plan` 调用独立的 Wall-X 操作过程 VLM，输入总体任务和按旧到新排列的 1 或 3 个
时间点，输出未经修改的当前/下一子任务预测。它不是 VLA，不返回或执行机器人动作。

```json
{
  "task": "使用右夹爪拿起蓝色杯子。",
  "observations": [
    {
      "frame_index": 100,
      "face_image": "/tmp/robot_toolset_mcp/obs-head.jpg",
      "left_image": "/tmp/robot_toolset_mcp/obs-left.jpg",
      "right_image": "/tmp/robot_toolset_mcp/obs-right.jpg"
    }
  ],
  "language": "zh",
  "predict_time": false
}
```

启动 MCP 前设置 `WALLX_VLM_API_KEY`。`start_mcp.sh` 在该变量为空时也会
读取 `WALLX_VLM_API_KEY_FILE`，默认文件为
`~/.config/robot_mcp/wallx_vlm_api_key`；密钥不属于 MCP tool 参数。图片必须是
allowlist 内的绝对路径；可用冒号分隔的
`WALLX_VLM_ALLOWED_IMAGE_ROOTS` 覆盖 YAML。默认只允许 MCP artifact 目录。
三时间点推荐间隔 8 帧，并且可选腕部视角必须在每个时间点同时存在。

地址可由 `SAM3_GRPC_ADDR`、`OBJECT_POSE_GRPC_ADDR`、`GRASP_GRPC_ADDR`、
`ROBOCONTROL_RPC_ADDR`、`COLLISION_GRPC_ADDR`、`VLA_WS_URI`、`WALLX_VLM_BASE_URL`、
`WALLX_VLM_TIMEOUT_SECONDS` 和 `WALLX_VLM_ALLOWED_IMAGE_ROOTS` 覆盖。

## 运动安全

`execute_action`、`robot_set_grippers`、`robot_return_home` 和
`run_vla` 默认只预览；必须显式传 `confirm_motion=true` 才执行。
`execute_action` 的 `actions` 接受单个 14D action 或 `N×14` chunk。Desktop RPC 在进入
控制模式前读取当前实测状态并将其作为 PCHIP 起点；插值密度使用 RPC 配置默认值。
RoboDojo 自己完成控制插值，MCP 不再注入外部插值或动作对齐。
其中 `run_vla` 只暴露 `task`、`subtask`、`confirm_motion` 和正整数 `rounds`。
`task` 是粗粒度任务，`subtask` 是当前细粒度指令；请求固定发送
`infer_mode=flow`。`rounds` 没有人为上限，每轮都会重新获取三路 RGB 和当前机器人
状态，保留服务返回的完整 33-step chunk，；Desktop 使用 `pchip`，仿真由后端负责插值。图片由客户端编码
成 JPEG base64，不在 MCP 侧 resize。
取消 lease 只移除了所有权/心跳鉴权，不会移除服务端工作区、跳变、速度、跟踪误差、
幂等 `request_id` 和 SafeStop 检查。

## Policy

`policies/` 保存声明式、可审计的通用工作流。MCP 只允许运行代码中明确注册
的 `implementation`，不会动态执行该目录中的 Python 或 shell 文件：

- `policy_list`：列出 policy、参数和安全声明；
- `policy_get(name)`：读取单个 policy；
- `policy_run(name, arguments)`：运行 allowlist 内的 policy。

当前注册：

- `backfill_plan_query_images`：给历史 Plan `call_id` 补充输入图片日志附件；
- `head_rgbd_target_cloud`：原始头部 depth + 彩色 mask → D2C 对齐点云；
- `object_name_to_grasp_pose`：唯一输入是 `obj_name`；当前 Head RGB-D → SAM3
  mask → D2C 点云 → AnyGrasp 候选 → 当前 Head/Right RGB 中共同的 tag16h5
  → 右臂 neutral/control 坐标系中的 `grasp_poses` 列表。

`object_name_to_grasp_pose` 要求机器人静止，且 52.5 mm 的 16h5 标定板 Tag 8
或 Tag 29 同时出现在 Head 与 Right RGB。它不复用某一帧的 Head→Right 矩阵，
而是每次用 PnP 重新计算 `T_right_camera_from_head`，再结合当前右法兰位姿和固定
右手眼矩阵得到 `T_right_control_from_head`。每个列表元素同时返回 TCP 位姿和可发给
`end_pose` 控制器的法兰位姿；转换包含 AnyGrasp `depth`、绕局部 X 轴 180°的轴映射
和 162 mm TCP 补偿。标定诊断包含共同/采用的 Tag、重投影误差、Tag 间离散度、
图像与状态时间差和全部变换矩阵。

所有 policy 都声明 `robot_motion: false`；上述 policy 只计算候选，不执行机械臂。
标定参数位于 `policies/calibration/right_16h5_handeye.yaml`，D2C 参数仍独立位于
`policies/calibration/head_camera_d2c.yaml`。
Policy 目录由 `mcp.policy_dir` 或
`ROBOT_TOOLSET_POLICY_DIR` 配置；相对路径以 MCP YAML 所在目录为基准。

## Recording

- `robot_record_status`：查询 RecorderAct 当前状态；
- `robot_record_start(bag_name, topic_name=...)`：开始录制并返回
  `recording_token`；
- `robot_record_stop(recording_token=...)`：停止并等待回到 IDLE。

正常流程必须把 `start` 返回的 `recording_token` 原样传给 `stop`。空 token 仅作为
恢复手段，用于停止 RPC 当前持有的录制会话。录制接口不控制机械臂，也不需要 control
lease。

## MCP 宿主配置

```toml
[mcp_servers.robot_toolset]
url = "http://127.0.0.1:8000/mcp"
tool_timeout_sec = 300
enabled = true
```

审计日志默认位于 `/tmp/robot_toolset_mcp/mcp_calls.jsonl`。当 Plan 配置
`log_input_images: true` 时，每次 `plan` 的 `tool_start.arguments.input_images`
会记录各时间点/视角的原路径、附件路径、大小和 SHA-256；图片快照按 `call_id`
保存在 `/tmp/robot_toolset_mcp/plan_query_inputs/<call_id>/`。任务文本和模型预测
仍保持脱敏，不写入审计日志。可用 `WALLX_VLM_LOG_INPUT_IMAGES` 和
`WALLX_VLM_LOG_IMAGE_DIR` 覆盖这两个设置；图片附件不会自动清理。
