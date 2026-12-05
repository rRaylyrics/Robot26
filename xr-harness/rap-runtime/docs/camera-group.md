# cam.rgb 与相机坐标

`cam` 是 `camera_group` 设备节点，parent 为 robot；camera.front / camera.wrist1 / camera.wrist2 的 parent 为 cam。节点 ID 沿用原值。

`cam.rgb` 是 access=read 的聚合观察能力，明确依赖三路 camera.rgb，不占写资源。没有新增 RPC、公共消息类型或客户端方法。ONCE 返回一帧，CONTINUOUS 仍使用 Read 的 rate_hz / cancel。

## 返回与调用

维持“一目标对应一个顶层 Sample”的约定。cam.rgb 的 Sample.encoding 是 application/json，values 是 Describe.output 声明的结构：

```text
DataFrame.samples[0]
  target = cam.rgb
  timestamp_unix_ns = 原始采集时间
  values:
    capture_id / episode_id / simulation_step
    images: [
      {target: camera.front.rgb,       data: Base64 PNG, encoding: png, frame_id, timestamp_unix_ns, clock_id, timestamp_source},
      {target: camera.wrist1.rgb,  data: Base64 PNG, encoding: png, frame_id, timestamp_unix_ns, clock_id, timestamp_source},
      {target: camera.wrist2.rgb, data: Base64 PNG, encoding: png, frame_id, timestamp_unix_ns, clock_id, timestamp_source}
    ]
```

嵌套 timestamp_unix_ns 使用十进制字符串，避免 Struct 的双精度数丢失纳秒精度。所有图像使用同一原生 capture 的时间，不是顺序调用三个 RPC 后拼接。PNG Base64 直接复用状态进程编码结果；相较单路 bytes 有 Base64 体积开销，换取不增加协议消息。每次必须返回三路；相机缺失/失败时整个 Read 报错，不能伪装成完整快照。

```python
import base64
from rap.client import Client
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb

async def observe(address):
    async with Client(address) as client:
        frame = await client.read(pb.ReadRequest(targets=[
            pb.TargetRef(instance_id="cam", capability="rgb"),
        ]), timeout=10).read()
        group = dictionary(frame.samples[0].values)
        return {image["target"]["instance_id"]: base64.b64decode(image["data"])
                for image in group["images"]}
```

可在同一次 Read 额外选择 left/right.state 和各相机 camera_geometry，全部来自同一快照。选择 cam.rgb 与某个子相机 rgb 会显式返回两份所请求数据，不自动删掉目标。

## 不增加 cam.state

逻辑组没有自身坐标系；树表示归属，calibration.mount 表示安装。

若 head 指 camera.front，`T_A_B` 表示将 B 中的点变换到 A：

```text
T_head_wrist = inverse(T_world_head) @ T_world_wrist
```

对刚性安装在 TCP 上的腕部相机：

```text
T_world_wrist = T_world_tcp @ T_tcp_wrist
```

其中 arm.state 提供动态 T_world_tcp，Describe 中腕部 camera_geometry 的 calibration.mount 提供静态 T_tcp_wrist。当前 front 相机的 mount.parent_frame 是 environment_world 时，head 的世界变换也是静态标定。若 head 可动，仍需要它自己的动态位姿。若 mount.parent_frame 不是 TCP，必须使用实际安装 link 的位姿，不能套用 TCP 公式。

每路 camera_geometry 仍保留同采集的 K、T_world_camera 和 capture_id，供直接使用或核对推导值。不再在 cam 上重复存一份动态矩阵，也不新增两两坐标变换状态。不要混用不同 capture 的 arm state 与图像。
