# Robot toolset (cerebellum_robot)

English | [中文](README.zh.md)

The toolset provides Python clients and an MCP bridge for vendor perception services (sam3, object_pose, grasp), motion gRPC, and VLA inference.

- Python package `cerebellum_robot` lives in `src/cerebellum_robot/`. Its former name was `robot_toolset_mcp`.
- `python -m cerebellum_robot.server` starts the stdio MCP service. Public tool names such as `vla_infer_and_execute` and `robot_obs` remain stable.
- `robot.yaml` configures service addresses, the VLA endpoint, and VLM and planning services. Override it with `CEREBELLUM_ROBOT_CONFIG`.
- `policies/` holds metadata for allowlisted workflows.
- `start_robot.sh` creates a virtual environment, installs the package in editable mode, and starts MCP.
- See `docs/MCP.md` and [VENDOR_SOURCES.md](../../docs/reference/VENDOR_SOURCES.md) for upstream documentation and history.

`platform/motion_loop.py` imports `ToolsetBridge` directly through `sys.path`. It does not use the MCP transport.

## Depth in observations (2026-09-17)

`RobotRpc.get_obs()` defaults to `rgb_only=True`. The VLA packet carries state, views, and the instruction. `vla.py build_observation` has no depth field, `motion_loop` uses `observation["rgb_paths"]`, and the memory lane does not consume depth. This avoids waiting for four aligned channels within 100 ms, falling back to SDK capture for missing or slow depth, and saving `obs-*-depth.png` for every observation.

- For depth, call `get_obs(rgb_only=False)` or set `CEREBELLUM_ROBOT_OBS_DEPTH=1`. The environment override applies to the next observation.
- Missing depth returns `depth_path=""`, `depth_missing=true`, and `depth_error` from `ArtifactStore.save_observation`. It logs `observation_depth_missing`. The three RGB views are still required.

## Dependencies and host installation

The container image installs all dependencies. On a host or in your own virtual environment, install the package before running `cerebellum_robot` or `motion_loop.py`. See `[project.dependencies]` in `pyproject.toml` for grpcio, protobuf, NumPy, Pillow, PyYAML, mcp, msgpack, msgpack-numpy, and websockets.

```bash
pip install -e /path/to/xr-cerebellum/cerebellum/robot
# 或一键脚本（自动建 venv + editable install + 起 MCP server）：
bash /path/to/xr-cerebellum/cerebellum/robot/start_robot.sh
```

When a dependency is missing, `motion_loop.py` reports `cerebellum_robot is unavailable` with its cause, such as `ModuleNotFoundError: No module named 'yaml'`. Installing the package also installs PyYAML and the other dependencies.
