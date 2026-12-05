# vendor 厂商服务调试客户端

[English](README.md) | 中文

本目录是上游 `robot_toolset` 厂商服务客户端的快照（来源与快照时间见
`docs/reference/VENDOR_SOURCES.md`），只保留三个感知服务的 gRPC 调试客户端。
它们只做协议适配和输入序列化，client 端仅需 numpy + Pillow + grpcio，
不安装或加载 SAM3、FoundationPose、GSNet、AnyGrasp、Torch 或 CUDA。

完整 Python 接口、参数和返回值见 [docs/API.md](docs/API.md)；MCP 工具的
协议适配与工具清单见 [docs/MCP.md](docs/MCP.md)。

## 目录结构

```text
vendor/
├── sam3_client/         # 检测与分割（默认 localhost:50051）
├── object_pose_client/  # 6D pose 与 CAD-free 定位（默认 localhost:50052）
├── grasp_client/        # 点云抓取位姿（默认 localhost:50053）
└── docs/                # API / MCP 说明
```

## 使用

三个包相互独立，直接 import 即可；地址可用 `set_address(...)` 覆盖，或用
环境变量 `SAM3_GRPC_ADDR` / `OBJECT_POSE_GRPC_ADDR` / `GRASP_GRPC_ADDR` 指定：

```python
from sam3_client import set_address, segment_object

set_address("192.0.2.69:50051")
mask = segment_object("head_camera.jpg", prompt="red bean bag")["mask"]
```

各包公开函数（详见 [docs/API.md](docs/API.md) 第 5–7 章）：

- `sam3_client`：`detect_object`、`segment_object`、`detect_object_all`、
  `health`、`close`
- `object_pose_client`：`estimate_object_pose`、`locate_object`（别名
  `locate_obj`）、`health`、`close`
- `grasp_client`：`estimate_grasp_poses`、`health`、`close`

真机 RPC（状态、租约、运动、录像、VLA 编排）不经过本目录，由
`cerebellum/robot/` 的 `cerebellum_robot` MCP 层提供。
