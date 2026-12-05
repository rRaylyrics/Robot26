# MCP 部署

## 启动

```bash
bash start_robot.sh                 # stdio
bash start_robot.sh streamable-http # HTTP :8000/mcp
```

（上游文档仍以旧脚本名指同一启动入口；本仓库已随上游 `client/` 目录收编改名，
请在 `cerebellum/robot/` 目录下执行上面的命令。）

启动脚本优先使用 `conda enpire`，否则在脚本旁创建 `.venv`。它只安装和启动
`cerebellum_robot`，不再安装独立 Python client 或 `robotctl`。

## 配置

```yaml
mcp:
  transport: streamable-http
  host: 127.0.0.1
  port: 8000
  artifact_dir: /tmp/cerebellum_robot
  log_path: /tmp/cerebellum_robot/mcp_calls.jsonl
  policy_dir: policies

services:
  sam3: 192.0.2.69:50051
  object_pose: 192.0.2.69:50052
  grasp: 192.0.2.69:50053
  robocontrol: 192.0.2.10:50054
  plan:
    base_url: https://planner.example.com
    api_key_env: WALLX_VLM_API_KEY
    model: example-wallx-vlm
    timeout_s: 120
    allowed_image_roots:
      - /tmp/cerebellum_robot
    max_concurrency: 1
    max_pending: 4
    log_input_images: true
    log_image_dir: /tmp/cerebellum_robot/plan_query_inputs
```

机器人 RPC 无 API key、无控制 lease。MCP 不需要密钥文件。VLM 的
`OPENAI_API_KEY` 与机器人 RPC 无关，仍按 VLM 服务配置使用。

## Plan

`plan` 调用独立的 Wall-X 操作过程 VLM，输入总体任务和按旧到新排列的 1 或 3 个
时间点，输出未经修改的当前/下一子任务预测。它不是 VLA，不返回或执行机器人动作。

```json
{
  "task": "使用右夹爪拿起蓝色杯子。",
  "observations": [
    {
      "frame_index": 100,
      "face_image": "/tmp/cerebellum_robot/obs-head.jpg",
      "left_image": "/tmp/cerebellum_robot/obs-left.jpg",
      "right_image": "/tmp/cerebellum_robot/obs-right.jpg"
    }
  ],
  "language": "zh",
  "predict_time": false
}
```

启动 MCP 前设置 `WALLX_VLM_API_KEY`。`start_robot.sh` 在该变量为空时也会
读取 `WALLX_VLM_API_KEY_FILE`，默认文件为
`~/.config/robot_mcp/wallx_vlm_api_key`；密钥不属于 MCP tool 参数。图片必须是
allowlist 内的绝对路径；可用冒号分隔的
`WALLX_VLM_ALLOWED_IMAGE_ROOTS` 覆盖 YAML。默认只允许 MCP artifact 目录。
三时间点推荐间隔 8 帧，并且可选腕部视角必须在每个时间点同时存在。

通用的“最新 Replay → 三路三时间点 → `plan`”命令会启动一次 stdio MCP，自动
读取最近片段、选择最接近 8 帧间隔的三个同步样本，并把上一子任务传给模型：

```bash
cd /tmp
~/miniconda3/envs/enpire/bin/python \
  ~/Documents/Project/robot_toolset/client/examples/plan_latest_replay.py \
  "Put all the objects on the table into the box." \
  --previous-subtask "Move the paper carton."
```

任务参数省略时默认使用 `Put all the objects on the table into the box.`；首次规划可
省略 `--previous-subtask`。脚本现在是 `policy_run(name="plan_latest_replay")` 的薄
客户端；policy 内部调用 `robot_replay_get_clip` 和 `plan`，样本不足时自动扩大
Replay 窗口重试。它不会调用任何运动工具，也不需要为每次规划生成临时 Python 文件。

旧的按 Replay 倒数第 1、10、20 个样本取帧示例仍可使用：

```bash
cd /tmp
~/miniconda3/envs/enpire/bin/python \
  ~/Documents/Project/robot_toolset/client/examples/plan_replay_frames.py \
  "把红色沙包放入纸箱"
```

旧脚本只调用 MCP 的 `robot_replay_status`、`robot_replay_get_frame` 和 `plan`。
传入的任务必须是真实任务，不能预先写入画面中不存在的物体。

地址可由 `SAM3_GRPC_ADDR`、`OBJECT_POSE_GRPC_ADDR`、`GRASP_GRPC_ADDR`、
`ROBOCONTROL_RPC_ADDR`、`VLA_WS_URI`、`WALLX_VLM_BASE_URL`、
`WALLX_VLM_TIMEOUT_SECONDS` 和 `WALLX_VLM_ALLOWED_IMAGE_ROOTS` 覆盖。

## 运动安全

`robot_execute_action_chunk`、`robot_set_grippers`、`robot_return_home` 和
`vla_infer_and_execute` 默认只预览；必须显式传 `confirm_motion=true` 才执行。
取消 lease 只移除了所有权/心跳鉴权，不会移除服务端工作区、跳变、速度、跟踪误差、
幂等 `request_id` 和 SafeStop 检查。

## Policy

`policies/` 保存声明式、可审计的通用工作流。MCP 只允许运行代码中明确注册
的 `implementation`，不会动态执行该目录中的 Python 或 shell 文件：

- `policy_list`：列出 policy、参数和安全声明；
- `policy_get(name)`：读取单个 policy；
- `policy_run(name, arguments)`：运行 allowlist 内的 policy。

当前注册：

- `plan_latest_replay`：最新 Replay → 三路三个时间点 → advisory `plan`；
- `backfill_plan_query_images`：给历史 Plan `call_id` 补充输入图片日志附件。

两者都声明 `robot_motion: false`。`plan_latest_replay` 的内部 `plan` 调用仍会生成
独立审计事件并保存 9 张输入图片。Policy 目录由 `mcp.policy_dir` 或
`ROBOT_TOOLSET_POLICY_DIR` 配置；相对路径以 MCP YAML 所在目录为基准。

## Recording

- `robot_record_status`：查询 RecorderAct 当前状态；
- `robot_record_start(bag_name, topic_name=...)`：开始录制并返回
  `recording_token`；
- `robot_record_stop(recording_token=...)`：停止并等待回到 IDLE。

正常流程必须把 `start` 返回的 `recording_token` 原样传给 `stop`。空 token 仅作为
恢复手段，用于停止 RPC 当前持有的录制会话。录制接口不控制机械臂，也不需要 control
lease。

## Replay

机器人 RPC 在本体磁盘维护三路 RGB + 双臂状态滑动窗口，MCP 只查询和获取：

- `robot_replay_status`：查询可用时间范围；
- `robot_replay_start(window_s=30, sample_hz=5)`：启动或调整窗口；
- `robot_replay_stop(clear_buffer=false)`：停止但默认保留最后窗口；
- `robot_replay_get_frame(timestamp_unix_ms=0, offset_ms=...)`：获取最近同步帧；
- `robot_replay_get_clip(start_timestamp_unix_ms=0, start_offset_ms=-30000,
  duration_ms=30000)`：下载一段，保存三路 MJPEG、状态 JSONL，并可转 MP4。

`timestamp_unix_ms=0` 时 offset 相对机器人端最新帧，例如 `offset_ms=-5000` 表示约
5 秒前。机器人原始缓存保存在部署配置指定的目录，下载结果位于 MCP
配置的 `artifact_dir`。

**待机默认不采样（2026-09-11「待机回放不再常开」）**：窗口是按需的。两个任务
之间采样停着、`status.running=false`，这是正常状态而不是故障。原因：窗口每个
样本要写三张 JPEG + 状态，30 Hz 约 6.8 MB/s（≈590 GB/天）全落在本体系统盘
（QLC NVMe）上，而待机窗的内容从不被消费——下一个任务开窗时
`clear_buffer=true` 会把待机窗整个清掉，所以它既不是实时源也不是前置卷。

因此：

- **要「实时」就显式开窗**：`robot_replay_start(window_s=30, sample_hz=5)`，
  之后 `get_frame`/`get_clip` 读到的是开窗**之后**录下的画面（刚开窗头一两拍
  缓冲还是空的，`get_frame` 会报 `replay buffer is empty`，等一拍再来）。无人
  读取超过 `replay_idle_close_s`（默认 300 秒）窗口自行停止、`running` 变回
  false；要继续用就重新 `start`。
- **不开窗也能读**：盘上留存的样本（上一次任务或上一次开窗的最后一段）照常可读，
  `robot_replay_status` 的 `latest_timestamp_unix_ms` 就是它的新鲜度。
  `get_frame` 返回的是那一帧的历史，不是"现在"——判新鲜度务必看
  `latest_timestamp_unix_ms` 与当前时间的差，别把历史帧当实时帧用。
- **裁剪时机**：停采样后窗口按最后样本时刻**冻结**保留（不会被时间磨掉）；但
  **开窗会按新窗口重裁**——`robot_replay_start(window_s=30)` 只留最近 30 秒，
  更早的样本就此删除。所以"先回看上一轮的尾巴"和"开新窗"顺序别弄反。

## Codex 配置

```toml
[mcp_servers.robot_toolset]
url = "http://127.0.0.1:8000/mcp"
tool_timeout_sec = 300
enabled = true
```

审计日志默认位于 `/tmp/cerebellum_robot/mcp_calls.jsonl`。当 Plan 配置
`log_input_images: true` 时，每次 `plan` 的 `tool_start.arguments.input_images`
会记录各时间点/视角的原路径、附件路径、大小和 SHA-256；图片快照按 `call_id`
保存在 `/tmp/cerebellum_robot/plan_query_inputs/<call_id>/`。任务文本和模型预测
仍保持脱敏，不写入审计日志。可用 `WALLX_VLM_LOG_INPUT_IMAGES` 和
`WALLX_VLM_LOG_IMAGE_DIR` 覆盖这两个设置；图片附件不会自动清理。
