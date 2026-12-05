# 单 worker 容器

[English](README.md) | 中文

本目录默认部署 Isaac 5.1；已验收的 6.1 普通进程部署见 [Isaac 6.1](../docs/isaac61.md)，不要直接把 5.1 基础镜像当成 6.1 使用。

一个容器包含 RAP 父进程及三个子进程：Isaac 控制/采集、状态/RGBD、录像编码。这里提供的是构建配置，不是仿真依赖安装器。
启用 WHEP 后，独立媒体管理进程启动 MediaMTX 和每相机一组 CPU 发布器 / FFmpeg 编码器。直接消费已有 RGB 共享帧，不经过 JPEG、不新增仿真或 GPU 实例。
基础镜像必须已安装 Isaac Sim 5.1、IsaacLab、cuRobo、NumPy、OpenCV；显式设置 `BASE_IMAGE` 和 `ISAAC_PYTHON`。IsaacLab、cuRobo 和 experience 路径必须与镜像布局一致。不要升级原有 Isaac 环境的 protobuf 来安装 RAP：RAP 使用独立 venv。

## 前提

- 为 `/tmp` 配置至少 256 MiB 的 tmpfs（当前 Compose 为 2 GiB），承载匿名 mmap 原始帧环。采集不写持久帧文件；录像仍写 `output/recordings/`。状态/录像错误分别在 `state.log`、`record.log`；`worker.log` 保留仿真日志。

- Linux NVIDIA GPU 主机，Docker Compose 和 NVIDIA Container Toolkit；先确认空闲显存与端口。没有提供旧主机的手工 GPU 设备 / 驱动库挂载兼容模式。
- `ROBODOJO_ROOT` 是未经修改的官方 RoboDojo checkout，HEAD 为 `f57e1633ffed59761bc8e568cfe7530c4b33381c`。Compose 只读挂载到 `/opt/RoboDojo`，不应用补丁，不挂载旧集成 checkout。子模块版本由该提交固定。
- `ROBODOJO_ASSETS` 是包含 `Eval_Layout/RoboDojo/arx_x5/0` 的完整 Assets 目录。目录中的链接必须能在容器内解析；主机绝对路径链接不能直接复用。
- 基础镜像的 IsaacLab / cuRobo 位于 `/workspace/RoboDojo/third_party`，此处只使用它们的依赖；实际环境源码从 `/opt/RoboDojo` 加载。

## 准备官方源码

创建新目录，不能 checkout/reset 正被其他 worker 使用的目录：

```bash
git clone --no-checkout https://github.com/RoboDojo-Benchmark/RoboDojo.git /srv/RoboDojo-official-f57e163
git -C /srv/RoboDojo-official-f57e163 checkout --detach f57e1633ffed59761bc8e568cfe7530c4b33381c
git -C /srv/RoboDojo-official-f57e163 submodule update --init --recursive
git -C /srv/RoboDojo-official-f57e163 diff --exit-code HEAD
```

RAP 的 `extensions/` 包保留动作执行、官方规划轨迹的关节列映射、保存布局对象 ID、关节初始状态和速度 reset 修复；`engine.py` 按 USD 声明恢复活动刚体的 PhysX 重力。官方源码仅提供固定 API，所有扩展随 RAP 镜像交付。

升级时需要同时构建新 RAP 镜像并将该 worker 的源码挂载改到新官方目录；回退时一并恢复旧镜像和旧源码挂载。不要直接替换正在运行的 worker 的源码目录。日志、录像继续写独立 output 卷，缓存写独立 cache 卷；不向官方源码写文件。

## 从开源 RoboDojo 开始部署

准备 Linux NVIDIA 主机、Docker、NVIDIA Container Toolkit 和 Git LFS。[RoboDojo 官方安装与资产下载文档](https://robodojo-benchmark.com/doc/usage/install-and-download/)提供仿真依赖和数据来源。用上面的固定提交和子模块，确保与本 RAP 适配器匹配。

1. 用固定提交构建官方 Isaac Sim 5.1 镜像。使用已安装的 Isaac Sim 6.1 环境时，按 [6.1 原生进程部署](../docs/isaac61.md)启动。
2. 下载机器人、物体、材质和布局资产。上游脚本可能创建 `Assets` 软链接。先取得资产的真实绝对路径，再把软链接移到旁边，让 Docker 能把资产挂载到容器内的 `/opt/RoboDojo/Assets`。
3. 保留下列变量再执行「构建和运行」。开源镜像与现有预置镜像的 Isaac Python 路径不同。

```bash
export ROBODOJO_ROOT=/srv/RoboDojo-official-f57e163
export BASE_IMAGE=robodojo-public:f57e163-isaac51
export ISAAC_PYTHON=/root/miniconda3/envs/RoboDojo/bin/python
docker build -t "$BASE_IMAGE" "$ROBODOJO_ROOT"
bash "$ROBODOJO_ROOT/scripts/init_assets.sh"
export ROBODOJO_ASSETS="$(realpath "$ROBODOJO_ROOT/Assets")"
test -d "$ROBODOJO_ASSETS/Eval_Layout/RoboDojo/arx_x5/0"
if [ -L "$ROBODOJO_ROOT/Assets" ]; then
  mv "$ROBODOJO_ROOT/Assets" "$ROBODOJO_ROOT/Assets.host-link"
  mkdir "$ROBODOJO_ROOT/Assets"
fi
```

在 `XR-Harness/rap-runtime` 中构建 RAP 镜像，按下方只读方式启动并运行探针。同机部署时，在「调试 → 运行参数 → System 0 执行层 → 添加」填写 `127.0.0.1:53170`。平台在另一台主机时，填写它可达的 gRPC 地址。打开详情核对实例 ID、能力声明、状态和相机。确认后先停掉只读容器，再使用同一端口启动可执行的仿真服务。

## 构建和运行

动作 profile v3 已移除单次 `steps`。升级前让客户端重新读取 Describe，删除动作参数和任务提示中的单次步数要求；MCP/policy 只传 schema 声明的字段。回合总预算配置保持原值。使用中的 worker 先等待空闲，再切换 RAP 与对应客户端，不能用旧工具 schema 发动作。`rap/adapters/robodojo/tools/probe.py --exercise` 已使用自动时长，实际步数与三路录像在报告中核对。

`move_joints` 直接走官方单周期关节插值，不再使用 RAP 的五次曲线或速度/加速度/jerk 限制。升级后重新读 Describe；关节预览返回一个控制周期，不能把它当作物理到位时间。默认 `target_reached` 仍根据实测误差判定；连续原生命令可显式使用 `commands_sent`。

回合成功的流式收尾修复随 RAP 镜像更新，无新配置、端口或官方源码补丁。返回 `stream_end_reason=episode_succeeded` 时客户端应读取最终结果，不重置或重发未执行尾部。构建/启动命令不变，使用中的实例仍等空闲后更新；the adapter documentation未部署线上。

在 `XR-Harness/rap-runtime` 目录操作；下列路径替换为实际值，端口先通过 `ss -ltn` 检查。

```bash
: "${BASE_IMAGE:?Set the provisioned Isaac base image}"
: "${ISAAC_PYTHON:?Set the interpreter path inside the base image}"
export ROBODOJO_ROOT="${ROBODOJO_ROOT:-/srv/RoboDojo-official-f57e163}"
export ROBODOJO_ASSETS="${ROBODOJO_ASSETS:-/srv/RoboDojo-assets}"
export RAP_PORT=53170
export GPU_ID=0
# 阅读并接受对应许可后配置：
export ACCEPT_EULA=Y
export OMNI_KIT_ACCEPT_EULA=YES

git -C "$ROBODOJO_ROOT" rev-parse HEAD
ss -ltn
mkdir -p "$ROBODOJO_ROOT/Assets"  # nested read-only bind mount target
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml config
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml build
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml up -d
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml logs -f
```

默认 loopback 绑定；需要局域网访问时显式 `export BIND_IP=0.0.0.0`，仅在可信网络使用。当前 gRPC 没有认证或 TLS。不同 worker 使用不同 Compose project、端口和输出卷，不能共享可写缓存或输出。

首次接入时，构建镜像后，用以下命令代替 `up -d`。用返回的容器 ID 查看日志及停止服务。

```bash
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml \
  run --detach --service-ports simulator --adapter robodojo --read-only \
  --bind 0.0.0.0:50056 --runtime-id robodojo-test --output /var/lib/rap/output
```

推荐 WHEP/WebRTC 预览（HTTP 和 UDP 均需空闲且客户端可达）：

```bash
export WHEP_BIND_IP=192.168.1.10
export WHEP_PORT=8889
export WHEP_UDP_PORT=8189
export RAP_WHEP_URL=http://192.168.1.10:8889
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml -f rap/adapters/robodojo/deploy/compose.whep.yaml config
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml -f rap/adapters/robodojo/deploy/compose.whep.yaml up -d
```

`rgb_stream` 返回三路 `/camera.front/whep`、`/camera.left_wrist/whep`、`/camera.right_wrist/whep`。浏览器通过 WHEP POST SDP 握手；不是普通视频文件 URL。MediaMTX 自带查看页 `/camera.front/` 可用于检查。小脑平台连接 RAP 后自动取链接并播放。
媒体使用独立进程，日志在 `whep.log`。默认各路以 最高 30 fps 编码，共用一次采集结果；慢编码不会阻塞控制。停采集超过 2 秒停止发布，恢复后播放器重连。启用 WHEP 不需要同时启用下方 MJPEG。UDP 内外端口必须一致，多 worker 使用不同端口；HTTPS 页面需 HTTPS 信令，公网穿透不在此配置范围内。

可选 HTTP MJPEG 预览（先确认端口空闲，替换为实际局域网 IP）：

```bash
export PREVIEW_BIND_IP=192.168.1.10
export PREVIEW_PORT=53158
export RAP_RGB_STREAM_URL=http://192.168.1.10:53158
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml -f rap/adapters/robodojo/deploy/compose.preview.yaml config
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml -f rap/adapters/robodojo/deploy/compose.preview.yaml up -d
```

Describe 会为三路 camera 增加 `rgb_stream`；RAP.Read ONCE 返回流 URL。
用 `curl --max-time 2 -o /tmp/front.mjpeg http://192.168.1.10:53158/rgb/camera.front.mjpg` 验证返回 multipart JPEG（持续流超时退出正常）。
`preview.log` 是独立进程日志。预览不保存文件，不影响手动 / 自动录像；仅面向可信网络，无认证。

检查（在装有 RAP 的 Python 环境）：

```bash
python -m rap.adapters.robodojo.tools.probe --address 127.0.0.1:53170 --report /tmp/rap-read.json
# 仅对独立验收回合：重置并执行小幅关节动作，生成录像
python -m rap.adapters.robodojo.tools.probe --address 127.0.0.1:53170 --exercise --report /tmp/rap-motion.json
```

获取录像与日志：

```bash
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml cp simulator:/var/lib/rap/output ./rap-output
docker compose -p rap-test -f rap/adapters/robodojo/deploy/compose.yaml stop
```

`stop` / `down` 不删除数据卷；不要使用 `down -v` 清除仍需保留的实验数据。健康检查只查询 Read(environment.state)，不运动、不重置。

在每个仿真实例上验证 Describe 和 Read，再启动回合。

相机标定由加载后的 SDK/USD 自动发现，无需填写额外矩阵配置；升级验收应检查三路 Describe `camera_geometry.semantics.calibration` 和同帧 State 的 `T_world_camera` / `T_world_tcp`。此次标定更新仅完成离线测试，未据此声明新的 GPU 验收；部署后仍需按[标定契约](../../../../docs/camera-calibration.md)核对实际安装关系。


### 可选节点 HTTP

选择空闲 `NODE_HTTP_PORT`，在现有 compose 命令中追加 `-f rap/adapters/robodojo/deploy/compose.nodes.yaml`。
容器内独立监听 50058；`BIND_IP` 控制主机绑定，默认 loopback。
访问 `http://<主机>:<NODE_HTTP_PORT>/rap` 查看树及各节点 URL。
它不替代 gRPC 或相机流端口，详见 [节点接口](../../../../docs/nodes.md)。

### 抓取 TCP 升级

Describe 的 `T_eef_tcp` 从官方 USD 夹指碰撞面和闭合关节参考位推导。`move_eef.target_pose` / `state.end_pose` 现在指固定抓取中心；原生 `link6` 单独以 `eef_frame` / `T_world_eef` / `eef_pose` 返回，内部转换后规划。升级后重新 Describe、读取状态，不复用旧 link6 数值为 TCP 目标。OpenPI 关节 VLA 绑定保持不变；EEF 模型需明确 `rap_binding.tool_reference=grasp_center` 且训练坐标确实匹配。

升级指尖几何元数据后，用 Describe 检查 arm state 的 `tcp_geometry.fingertip_extent`、`contacts[].collision_bounds_tcp_at_reference` 和 `opening_axis_tcp`。它们不改变抓取 TCP 或现有 EEF 目标；无需运动验收。

构建带动作状态轨迹的镜像时，可给现有 docker build 命令加上
`--build-arg RAP_REVISION="$(git rev-parse HEAD)"`（已提交的干净工作区）。
动作录像与 `states.jsonl.gz` 共用原有持久化 output 卷。记录进程用 Python 标准库 gzip 编码。

当前实验版使用 RAP v3 的 Describe/Write/Read。客户端必须使用同版绑定；取消原 Write 流即可停止该操作。Python SDK 不再提供 execute_action/get_status/reset_env 等旧包装。

SDK 三方法版本：read 始终返回流，用 async for 或 await call.read() 获取数据；单次 Write 发送一条后 done_writing()，或者传入只含一个 WriteInput 的迭代器。旧客户端的 write_once/write_stream/stream_read/describe_devices 已删除，需同步更新调用方。
