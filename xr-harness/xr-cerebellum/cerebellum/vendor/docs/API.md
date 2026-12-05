# robot-toolset-client API 说明

本文档描述本仓 `vendor/` 内置三个调试客户端实际对外提供的 Python 接口：
`sam3_client`、`object_pose_client`、`grasp_client` 三个独立的 gRPC 单包
（client 端只需 numpy + Pillow + grpcio）。真机 RPC 由 `cerebellum/robot`
的 `cerebellum_robot` 提供，不在本目录。

## 1. 安装

```bash
conda activate enpire
pip install /path/to/robot_toolset/client
```

调用 Wall-X VLA WebSocket 时安装可选依赖：

```bash
pip install '/path/to/robot_toolset/client[vla]'
```

核心客户端不安装 Torch、CUDA、SAM3、FoundationPose 或 GSNet。

## 2. 服务、端口与别名

| 统一属性 | `request()` 服务名 | 默认端口 | 服务内容 |
|---|---|---:|---|
| `tools.sam3` | `sam3`、`sam` | 50051 | 检测与分割 |
| `tools.pose` | `pose`、`object_pose`、`objectpose` | 50052 | 6D pose 与 CAD-free 定位 |
| `tools.grasp` | `grasp` | 50053 | 点云抓取位姿 |
| `tools.robot` | `robot`、`robocontrol` | 50054 | 真机状态、租约、运动、录像、VLA 编排 |

属性别名：

```python
tools.object_pose is tools.pose
tools.robocontrol is tools.robot
```

地址解析优先级为：构造参数 > 对应环境变量 > `ROBOT_TOOLSET_HOST` + 默认端口。

环境变量：

- `ROBOT_TOOLSET_HOST`
- `SAM3_GRPC_ADDR`
- `OBJECT_POSE_GRPC_ADDR`
- `GRASP_GRPC_ADDR`
- `ROBOCONTROL_RPC_ADDR`
- `ROBOCONTROL_RPC_API_KEY`
- `VLA_WS_URI`
- `ROBOCONTROL_VLA_LOG_PATH`

## 3. 统一入口

### 3.1 `ToolsetClient`

```python
ToolsetClient(
    host=None,
    *,
    sam3_address=None,
    pose_address=None,
    grasp_address=None,
    robot_address=None,
    robot_api_key=None,
    timeout_s=5.0,
    motion_timeout_s=120.0,
    record_timeout_s=930.0,
)
```

推荐使用上下文管理器：

```python
from robot_toolset_client import ToolsetClient

with ToolsetClient("192.0.2.69") as tools:
    print(tools.health())
```

每个进程建议只保留一套服务地址配置。SAM3、Pose 和 Grasp 的兼容客户端使用
模块级 gRPC channel，新建另一个不同地址的 `ToolsetClient` 会更新该进程中的模块级地址。

### 3.2 `ToolsetConfig.from_env(...)`

```python
ToolsetConfig.from_env(
    *,
    host=None,
    sam3_address=None,
    pose_address=None,
    grasp_address=None,
    robot_address=None,
    robot_api_key=None,
    timeout_s=5.0,
) -> ToolsetConfig
```

返回解析后的四个服务地址、机器人 API key 和通用超时。

### 3.3 `tools.request(...)`

```python
tools.request("service.method", *args, **kwargs)
```

与属性调用等价：

```python
r1 = tools.sam3.segment_object("image.jpg", prompt="banana")
r2 = tools.request("sam3.segment_object", "image.jpg", prompt="banana")
```

有效推理操作：

```text
sam3.detect_object
sam3.segment_object
sam3.detect_object_all
sam3.health

pose.estimate_object_pose
pose.locate_object
pose.locate_obj
pose.health

grasp.estimate_grasp_poses
grasp.health
```

`robot.*` 可调用下文列出的 `RobocontrolClient` 公共方法。流、lease 和 recording
上下文管理器更推荐使用 `tools.robot.method(...)`，不要通过 `request()` 间接调用。

### 3.4 `tools.health(...)`

```python
tools.health(
    services=("sam3", "pose", "grasp", "robot")
) -> dict[str, dict]
```

逐个检查服务；单个服务失败不会让整体抛错：

```python
{
    "sam3": {"reachable": True, "healthy": True, ...},
    "robot": {
        "reachable": False,
        "healthy": False,
        "error": "...",
        "error_type": "...",
    },
}
```

### 3.5 `tools.close()`

关闭统一客户端持有的 gRPC channels。上下文退出时自动调用。

## 4. 通用输入约定

### RGB 图像

SAM3 与 Pose 接受：

- 文件路径 `str | pathlib.Path`
- JPEG/PNG 字节 `bytes | bytearray`
- `PIL.Image.Image`
- `numpy.ndarray`，通常为 `H×W×3` RGB

### 深度图

Pose 与 Grasp 接受：

- 16-bit PNG 路径或字节
- 整数 `numpy.ndarray`：按毫米编码为 `uint16`
- 浮点 `numpy.ndarray`：按米解释，乘 1000 后编码为 `uint16` 毫米

用于 2D mask 定位/抓取时，depth 必须已对齐到 RGB 像素，并与 mask、内参的
分辨率对应。

### 相机内参

```python
intrinsics = {
    "fx": 577.03,
    "fy": 576.44,
    "cx": 321.27,
    "cy": 236.95,
    "width": 640,
    "height": 480,
}
```

### mask

接受布尔/0-1 NumPy 数组或 PNG 字节；客户端编码成 8-bit PNG。

## 5. SAM3 接口

### `tools.sam3.detect_object(...)`

```python
detect_object(
    image,
    prompt: str,
    confidence_threshold: float = 0.5,
) -> dict
```

只返回框和置信度，不解码 mask：

```python
{
    "count": 1,
    "prompt": "banana",
    "image_size": [width, height],
    "boxes": [[x1, y1, x2, y2]],
    "scores": [0.95],
    "inference_ms": 123.4,
}
```

### `tools.sam3.segment_object(...)`

```python
segment_object(
    image,
    prompt: str,
    confidence_threshold: float = 0.5,
) -> dict
```

返回最高分实例：

```python
{
    "found": True,
    "mask": numpy.ndarray,  # H×W bool
    "box": [x1, y1, x2, y2],
    "score": 0.95,
    "prompt": "banana",
}
```

未找到时 `mask/box/score` 均为 `None`。

### `tools.sam3.detect_object_all(...)`

```python
detect_object_all(
    image,
    prompt: str,
    confidence_threshold: float = 0.5,
) -> list[dict]
```

返回所有实例，按 score 降序；每项包含 `box`、`score`、`mask`。

### `tools.sam3.health()`

```python
health(timeout_s=None) -> dict
```

字段：`healthy`、`version`、`model_loaded`、`device`。

## 6. Object Pose 接口

### `tools.pose.estimate_object_pose(...)`

```python
estimate_object_pose(
    rgb,
    prompt: str | None = None,
    *,
    depth=None,
    mask=None,
    mesh=None,
    server_mesh_path: str | None = None,
    camera_intrinsics: dict | None = None,
    backend: str = "auto",
    use_sam3: bool = True,
    sam3_address: str | None = None,
    confidence_threshold: float = 0.5,
) -> dict
```

- FoundationPose 需要 `depth + mask/prompt + mesh`。
- `mesh` 可为 OBJ/PLY 文件、字节或带 `export()` 的 mesh 对象。
- `server_mesh_path` 是服务端本地路径，不能与 `mesh` 同时传。
- 不提供内参时，客户端只会根据图像大小生成近似内参，不适合精确定位。
- 变换约定为 `T_camera_from_object`：`p_camera = R @ p_object + t`。

返回：

```python
{
    "found": True,
    "R": [[...], [...], [...]],  # 3×3
    "t": [x, y, z],             # 米，相机坐标系
    "score": 0.9,
    "box": [x1, y1, x2, y2],
    "mask": numpy.ndarray | None,
    "backend": "foundationpose",
    "prompt": "cup",
    "image_size": [width, height],
    "inference_ms": 123.4,
}
```

### `tools.pose.locate_object(...)`

```python
locate_object(
    sam3_result: dict,
    depth,
    camera_intrinsics: dict,
    *,
    frame_id: str | None = None,
    min_depth_m: float = 0.05,
    max_depth_m: float = 10.0,
    min_valid_pixels: int = 20,
    outlier_iqr_scale: float = 1.5,
) -> dict
```

CAD-free 单帧 3D 定位。`sam3_result` 直接传
`tools.sam3.segment_object(...)` 的返回值，服务端不再调用 SAM3。

返回：

```python
{
    "found": True,
    "reason": "",
    "position": [x, y, z],          # 有效点均值，米
    "position_median": [x, y, z],   # 中位数
    "bbox_3d": {
        "min": [x, y, z],
        "max": [x, y, z],
        "center": [x, y, z],
        "extent": [dx, dy, dz],
    },
    "pixel_center": [u, v],
    "box": [x1, y1, x2, y2],
    "mask_size": [width, height],
    "valid_depth_ratio": 0.9,
    "num_points": 1000,
    "frame_id": "hp60c_rgb_optical_frame",
    "source_score": 0.95,
    "source_box": [x1, y1, x2, y2],
    "prompt": "banana",
    "inference_ms": 5.0,
}
```

`tools.pose.locate_obj` 是完全相同的别名。

### `tools.pose.health()`

字段：`healthy`、`version`、`model_loaded`、`device`、`backend`。

## 7. Grasp 接口

### `tools.grasp.estimate_grasp_poses(...)`

```python
estimate_grasp_poses(
    pointcloud,
    *,
    target_mask_3d=None,
    target_mask_2d=None,
    depth=None,
    camera_intrinsics=None,
    gripper_width: float = 0.08,
    top_k: int = 10,
    backend: str = "auto",
) -> list[dict]
```

`pointcloud` 支持：

- `.npy` 或 `.ply` 路径
- NPY/PLY 字节
- `N×3` NumPy 数组
- 带 `.points` 属性的 Open3D 风格对象

目标过滤有两种方式：

- `target_mask_3d`：与点云点数对应的 0/1 数组。
- `target_mask_2d`：RGB mask；必须同时提供对齐 depth 和相机内参。

返回 score 排序的抓取列表：

```python
[
    {
        "position": [x, y, z],
        "orientation": [[...], [...], [...]],  # 3×3
        "quaternion": [qx, qy, qz, qw],
        "width": 0.06,
        "score": 0.85,
        "approach": "...",
        "backend": "gsnet",
    }
]
```

### `tools.grasp.health()`

字段：`healthy`、`version`、`model_loaded`、`device`、`backend`。
