# robot/ — 机器人工具集（cerebellum_robot）

[English](README.md) | 中文

小脑平台的**机器人工具集**：对厂商感知服务（sam3 / object_pose / grasp）、运动控制服务（motion gRPC）与 VLA 推理的 Python 客户端 + MCP 桥接层。

- Python 包：`cerebellum_robot`（`src/cerebellum_robot/`，原名 `robot_toolset_mcp`，已统一命名）；
- MCP 服务：`python -m cerebellum_robot.server`，stdio 传输，tool 名（`vla_infer_and_execute`、`robot_obs` 等）作为对外契约保持不变；
- 配置：`robot.yaml`（环境变量 `CEREBELLUM_ROBOT_CONFIG` 可覆盖）——服务地址、VLA 端点、VLM/plan 服务；
- 策略：`policies/`（白名单工作流元数据）；
- 启动脚本：`start_robot.sh`（自动建 venv + editable install + 启动 MCP server）；
- 上游原始说明保留在 `docs/MCP.md` 与上游仓库历史（见 [VENDOR_SOURCES.md](../../docs/reference/VENDOR_SOURCES.md)）。

小脑运动链路的入口（`platform/motion_loop.py`）通过 `sys.path` 直接使用本包的 `ToolsetBridge`，不走 MCP。

## 观测取图的深度口径（2026-09-17）

`RobotRpc.get_obs()` 默认 **`rgb_only=True`**：VLA 线包只有 `state` / `views` / 指令
（`vla.py build_observation` 里 depth 出现 0 次），`motion_loop` 只取 `observation["rgb_paths"]`，
`platform/memory_lane.py:180-181` 也注明"no snapshot consumer needs the depth channel"。
不取深度的收益是实打实的：motion 侧不必按四路对齐等 depth（100ms 容差）、不会因 depth 缺/慢
把整包回落 **SDK 取图**，也不再每拍落一张 `obs-*-depth.png`。

- 需要全量（含深度）时：显式 `get_obs(rgb_only=False)`，或设 `CEREBELLUM_ROBOT_OBS_DEPTH=1`
  （一键回退，下一次取图生效）；
- 深度缺失**不再报错**：`ArtifactStore.save_observation` 会返回 `depth_path=""` +
  `depth_missing=true` + `depth_error`，并打一条 `observation_depth_missing` 日志；
  RGB 三视图仍是硬契约。

## 依赖与安装（裸机 / 自己的 venv）

容器镜像内已预装全部依赖；但**在裸机或自己的虚拟环境**里直接跑 `cerebellum_robot` / `motion_loop.py` 时，必须先安装本包及其依赖（依赖清单以 `pyproject.toml` 的 `[project.dependencies]` 为准：grpcio、protobuf、numpy、Pillow、PyYAML、mcp、msgpack、msgpack-numpy、websockets）：

```bash
pip install -e /path/to/xr-cerebellum/cerebellum/robot
# 或一键脚本（自动建 venv + editable install + 起 MCP server）：
bash /path/to/xr-cerebellum/cerebellum/robot/start_robot.sh
```

缺依赖时的典型症状：`motion_loop.py` 报 `cerebellum_robot is unavailable`（真实根因如 `ModuleNotFoundError: No module named 'yaml'` 会一并打印）。装好本包即可消除，无需单独手装 PyYAML。
