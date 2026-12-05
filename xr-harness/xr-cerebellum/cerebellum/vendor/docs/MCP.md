# Robot Toolset MCP

`client/` 既是轻量 Python/gRPC client，也是统一 MCP 服务。根目录只放启动入口和
配置，Python 源码统一位于 `src/`。MCP 只做协议适配：
SAM3、Object Pose、Grasp 和 Robocontrol 仍分别运行在各自的 gRPC 服务端，MCP
进程不会加载 Torch、CUDA 或模型权重。

## 一键启动

```bash
cd ~/Project/robot_toolset
bash client/start_mcp.sh
```

启动脚本会：

1. 优先选择 conda `enpire`。
2. 找不到 `enpire` 时自动创建 client 自己的 `.venv`，不修改模型服务环境。
3. 首次运行自动安装 `client/` 及 MCP 依赖。
4. 自动加载 client 自带的 `mcp.yaml`。

启动脚本优先使用已有的 `ROBOCONTROL_RPC_API_KEY`；如果变量为空，则读取
`ROBOCONTROL_RPC_API_KEY_FILE` 指定的文件，默认是
`~/.config/robot_mcp/robocontrol_api_key`。密钥只导出给本机 MCP 子进程，不写入
YAML 或调用日志。
5. 按 YAML 的 `mcp.transport` 启动 MCP。

默认是 `stdio`，适合由 Codex、Claude Desktop 等 MCP host 拉起。临时覆盖为
Streamable HTTP：

```bash
bash client/start_mcp.sh streamable-http
```

默认端点为 `http://127.0.0.1:8000/mcp`。如果要允许其他机器访问，先在
`client/mcp.yaml` 中把 `mcp.host` 改为可信网卡地址，并配置防火墙或反向代理认证。

安装后也可直接执行：

```bash
robot-toolset-mcp --config ~/Project/robot_toolset/client/mcp.yaml
```

## 单文件配置

`client/mcp.yaml` 与代码、启动脚本放在同一个可独立复制的目录中。根目录
`config/server_*.yaml` 只属于模型服务器部署，不会被 MCP client 读取。

```yaml
version: 1

mcp:
  transport: stdio
  host: 127.0.0.1
  port: 8000
  artifact_dir: /tmp/cerebellum_robot
  log_path: /tmp/cerebellum_robot/mcp_calls.jsonl
  robot_api_key_env: ROBOCONTROL_RPC_API_KEY

services:
  sam3: 192.0.2.69:50051
  object_pose: 192.0.2.69:50052
  grasp: 192.0.2.69:50053
  robocontrol: 192.0.2.10:50054
  vlm:
    base_url: https://api.openai.com/v1
    api_key_env: OPENAI_API_KEY
    model: null
  vla:
    websocket_uri: wss://vla.example.com/infer
```

地址覆盖顺序是：环境变量 > YAML > localhost 默认端口。支持：

- `SAM3_GRPC_ADDR`
- `OBJECT_POSE_GRPC_ADDR`
- `GRASP_GRPC_ADDR`
- `ROBOCONTROL_RPC_ADDR`
- `ROBOCONTROL_RPC_API_KEY`
- `OPENAI_BASE_URL`
- `OPENAI_API_KEY`
- `ROBOT_TOOLSET_VLM_MODEL`
- `VLA_WS_URI`
- `ROBOT_TOOLSET_CONFIG`
- `ROBOT_TOOLSET_MCP_TRANSPORT`
- `ROBOT_TOOLSET_MCP_HOST`
- `ROBOT_TOOLSET_MCP_PORT`
- `ROBOT_TOOLSET_ARTIFACT_DIR`
- `ROBOT_TOOLSET_MCP_LOG_PATH`

API key 不写进 YAML；`robot_api_key_env` 只指定从哪个环境变量读取。

## MCP 工具

感知：

- `toolset_health`
- `sam3_detect`
- `sam3_segment`
- `sam3_segment_all`
- `object_locate`
- `object_locate_from_mask`
- `object_pose_estimate`
- `grasp_estimate`
- `vlm_query`
- `vla_infer`
- `vla_infer_and_execute`

机器人：

- `robot_health`
- `robot_get_state`
- `robot_get_obs`
- `robot_execute_action_chunk`
- `robot_set_grippers`
- `robot_return_home`
- `robot_safe_stop`

图片、深度图、点云和 mesh 都传 MCP 所在机器上的绝对文件路径。SAM3 mask 不直接
塞进 MCP JSON，而是保存到 `artifact_dir` 并返回 `mask_path`；后续可将该路径传给
`object_locate_from_mask` 或 `grasp_estimate`。`robot_get_obs` 同样不把大块图像塞进
JSON，而是保存三张 RGB JPEG 和一张 16-bit depth PNG，返回 `rgb_paths`、
`depth_path`、shape、dtype 和 ROS metadata。

`vlm_query`、`vla_infer` 和 `vla_infer_and_execute` 都是同步工具：一次 MCP
调用阻塞到请求完成或超时，不启动后台任务。`vla_infer` 只返回 14D action chunk，
不会申请机器人 lease。`vla_infer_and_execute` 默认也只完成推理和预览；只有显式
传入 `confirm_motion=true` 才申请短期 lease 并执行，结束后自动释放。

所有运动工具默认预览。只有显式设置 `confirm_motion=true` 才会申请带 heartbeat 的
短期控制 lease、执行命令并自动释放 lease。`robot_safe_stop` 是保护性停止，不要求
lease。

## MCP 工具调用日志

统一审计日志默认位于：

```text
/tmp/cerebellum_robot/mcp_calls.jsonl
```

每次工具调用写入 `tool_start` 和 `tool_end`；调用失败写入 `tool_error`。记录包含
毫秒时间戳、`call_id`、工具名、精简参数、耗时和精简结果。图片字节、数组内容和
名称包含 `api_key`、`token`、`secret`、`password` 的字段不会原样记录。

VLA 的 `tool_end` 额外记录：

- `inferred_action_count`：VLA 返回并通过校验的 action 数；
- `alignment.original_action_count`：截断前 action 数；
- `alignment.start_index` / `discarded_action_count`：最近 action 及截断数量；
- `alignment.remaining_action_count`：送往 RPC 的 action 数；
- `motion.requested_steps` / `interpolated_steps` / `executed_steps`：RPC 请求、插值及实际执行步数。

可以在 YAML 修改 `mcp.log_path`，或用环境变量覆盖：

```bash
export ROBOT_TOOLSET_MCP_LOG_PATH=/var/log/robot_toolset/mcp_calls.jsonl
```

查看最新调用：

```bash
tail -f /tmp/cerebellum_robot/mcp_calls.jsonl
```

## MCP host 配置示例

```json
{
  "mcpServers": {
    "robot-toolset": {
      "command": "bash",
      "args": [
        "/path/to/robot_toolset/client/start_mcp.sh"
      ],
      "env": {
        "ROBOCONTROL_RPC_API_KEY": "<set-outside-version-control>"
      }
    }
  }
}
```

## 离线协议测试

以下测试会真实启动 stdio MCP、枚举工具并调用一次运动预览，但不会连接模型服务、
申请机器人 lease 或发送运动：

```bash
python client/tests/smoke_mcp_protocol.py \
  --client-dir client \
  --python "$(command -v python)"
```
