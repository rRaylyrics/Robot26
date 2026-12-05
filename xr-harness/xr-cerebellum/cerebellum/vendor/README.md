# Vendor service debug clients

English | [中文](README.zh.md)

This snapshot of upstream `robot_toolset` contains gRPC debug clients for three perception services. See `docs/reference/VENDOR_SOURCES.md` for sources and snapshot dates. The clients adapt the protocol and serialize input. They require NumPy, Pillow, and grpcio. Model and GPU dependencies such as SAM3, FoundationPose, GSNet, AnyGrasp, Torch, and CUDA belong on the service side.

See [docs/API.md](docs/API.md) for Python interfaces, parameters, and return values, and [docs/MCP.md](docs/MCP.md) for MCP adapters and tools.

## Directory layout

```text
vendor/
├── sam3_client/         # 检测与分割（默认 localhost:50051）
├── object_pose_client/  # 6D pose 与 CAD-free 定位（默认 localhost:50052）
├── grasp_client/        # 点云抓取位姿（默认 localhost:50053）
└── docs/                # API / MCP 说明
```

## Usage

Import each package independently. Override addresses with `set_address(...)` or `SAM3_GRPC_ADDR`, `OBJECT_POSE_GRPC_ADDR`, or `GRASP_GRPC_ADDR`.

```python
from sam3_client import set_address, segment_object

set_address("192.0.2.69:50051")
mask = segment_object("head_camera.jpg", prompt="red bean bag")["mask"]
```

Public functions are listed in sections 5–7 of [docs/API.md](docs/API.md).

- `sam3_client` provides `detect_object`, `segment_object`, `detect_object_all`, `health`, and `close`.
- `object_pose_client` provides `estimate_object_pose`, `locate_object` (alias `locate_obj`), `health`, and `close`.
- `grasp_client` provides `estimate_grasp_poses`, `health`, and `close`.

The `cerebellum_robot` MCP layer in `cerebellum/robot/` handles device state, leases, motion, recording, and VLA orchestration.
