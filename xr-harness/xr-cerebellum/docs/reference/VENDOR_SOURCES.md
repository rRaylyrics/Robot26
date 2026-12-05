# Vendored sources（内置代码来源清单）

小脑平台把运行所需的全部应用代码整理在本仓库内（`cerebellum/` 四层布局），部署时**不再克隆任何外部代码仓库**。唯一保留的外部依赖是厂商层的基础服务（见下）。

## 目录 → 来源

| 项目内目录 | 来源 | 快照 |
|---|---|---|
| `cerebellum/platform/` | 本项目维护的编排层（HTTP server / motion loop / watcher / mail / vla_backends） | 本项目 |
| `cerebellum/motion/` | 上游 GitLab `alansong/robocontrol_rpc`（gRPC 运动控制服务），叠加本项目 patch 与覆盖文件 | 取自验证过的镜像 `xr-harness/robocontrol-rpc:local`（sha256:8d77d02…，2026-08-16T15:56）并补上最新 `test_gripper_ros2.patch` |
| `cerebellum/robot/` | 上游 GitLab `alansong/robot_toolset` 的 MCP 实现（原名 xr_robot_mcp，本机维护 checkout），已更名 `cerebellum_robot` | git commit `e6645dd`（2026-08-16 14:26） |
| `cerebellum/vendor/` | 上游 `robot_toolset` 的厂商服务调试客户端（sam3 / object_pose / grasp） | 同上镜像快照 |
| `cerebellum/rap_runtime/` | 上游 GitLab `agent/rap-runtime` 的 collection 分支（RAP v2 runtime / machine adapters / map / 网页控制台） | commit `0c093dd`（2026-11-03，MR !31/!33） |

各来源的许可与上游说明保留在各自目录内（`cerebellum/motion/README.md`、`cerebellum/robot/docs/`、`cerebellum/vendor/README.md`）；RAP 另见 `cerebellum/rap_runtime/SOURCE.md`。

## 本项目对 vendored 代码的修改（追踪）

1. **`motion/backend.py`**：整个文件为本项目维护版（gripper 走 ROS2 话题而非 SDK、控制会话空闲保活 5 s、状态读回缓存等）。
2. **`motion/config.json`**：本项目维护（VLA 放宽的 SafetyConfig：`software_motion_limits_enabled=false` 等，按运维要求）。
3. **四个 patch（已应用到 `motion/` 内代码，归档在 `cerebellum/motion/patches/robocontrol_rpc/` 供升级时参考）**：
   - `controller_cadence.patch`：160 Hz 绝对时间表节拍 + `motion_end_reason` 记录；
   - `controller_passthrough.patch`：`software_motion_limits_enabled=false` 时透传夹爪与位姿（软件限位按运维要求关闭，厂商固件限位不动）；
   - `final_state_retry.patch`：运动结束后读最终状态失败不影响 chunk 成败；
   - `test_gripper_ros2.patch`：离线测试适配（rclpy）。
4. **`platform/`**：本项目维护的小脑编排层（server / motion_loop / watcher / mail + `vla_backends.json`）。
5. **命名统一**：包名 `robot_toolset_mcp` → `cerebellum_robot`；proto `robocontrol.rpc.v1/RobocontrolService` → `cerebellum.motion.v1/CerebellumMotion`（`motion.proto`）；环境变量统一 `CEREBELLUM_*` 前缀。
6. **删除 `vendor/robocontrol_client/`（2026-08-30，纯删除）**：该包 `__init__.py` 导入的 `motion_pb2` 在本仓从未存在，自仓库剥离起即 `ImportError`，从未被生产三层（platform / motion / robot）引用；真机 RPC 已由 `cerebellum_robot` 的演化超集实现。同时删除依赖它的 `vendor/get_obs.py`、依赖本仓不存在的 `robot_toolset_client` 的 `vendor/test_robocontrol_client.py`，并清理 `vendor/README.md`、`vendor/docs/API.md` 中的对应说明。

## 保留的外部依赖（厂商基础服务，刻意不内置）

| 依赖 | 形态 | 说明 |
|---|---|---|
| Desktop SDK | 原厂机器人运行环境 | Desktop RAP 连接已运行的 SDK，安装方式见 [XR Harness 部署指南](../../../DEPLOY.md#install-rap) |
| 厂商机器人运行时 | 宿主机已运行的 `desktop-*` 容器组 | SDK `:50051`（模式/心跳/状态）、ROS2 话题（`pose_cmd` / gripper controller）、MediaMTX 相机流；小脑通过 RAP 访问设备 |
| `/opt/xr/config` | 宿主机目录（只读挂载） | CycloneDDS 配置 |
| 感知 / VLM 服务 | 网络服务 | `robot.yaml` 配置的感知、VLM 和规划服务地址 |
| VLA 推理服务 | 网络服务 | `vla_backends.json` 注册的三套 WallX 服务（见 `VLA_BACKENDS.md`） |

## 升级 vendored 代码的方法

1. 从来源仓库取新代码到临时目录；
2. 用 `git diff` 对比 `cerebellum/motion`（或另两个目录），把第 1–5 条的本项目修改重新应用到新版本；
3. 通过 XR Harness 重新安装并运行 `./xr-harness doctor`；
4. 更新本文件的快照信息。
