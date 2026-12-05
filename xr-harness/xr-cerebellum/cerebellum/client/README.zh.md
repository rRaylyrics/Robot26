# Client 与 WebUI 分离

[English](README.md) | 中文

常驻 Client 运行时与浏览器控制台及其 HTTP 传输分开，保留原有 API 和 System0 gRPC 协议。早期实现使用 `robocontrol_rpc/` 子模块。当前部署从同一个 XR Harness 总仓中的 `rap-runtime/` 启动 RAP。一个 Client 进程拥有一个运行时，WebUI、CLI 和 MCP 都调用它。刷新或重新构建 WebUI 不会重启任务。

2026-09-17 合入主分支 `7299fa07` 时保留了这一运行时结构，并引入持久化收尾及上传队列、采集统计、遥操入口、宿主插件、HTTP 改进和新版控制台。Python API 和 HTTP `/run` 共用 `platform/domains/run_admission.py`。当前流程见[开发指南](../../docs/development.md)。

```text
web/                         independent Vue UI and reverse proxy
        HTTP commands, status, logs and artifacts
client/http_api.py           compose platform/routes/, static hosting, API server
client/service.py            Python ClientRuntime interface
client/runtime.py            shared state and main's domain composition
platform/domains/            admission, lifecycle, control, System0 and other domains
platform/routes/             main's existing HTTP route mixins
platform/                    Monitor, Watcher, motion loop and recording modules
robot/                       model/robot protocol clients
        gRPC
adapter/ + motion/           hardware/simulation, cameras, input events and execution
```

`platform/server.py` 保留兼容启动入口和导入别名，与新入口共享同一运行时模块、状态、动作队列和接管状态机。

## 本地开发

部署统一使用 [XR Harness](../../../DEPLOY.md)。调试 API 时，可在 `xr-cerebellum/` 安装机器人依赖并启动本地服务。

```sh
python -m pip install ./cerebellum/robot
PYTHONPATH="$PWD/cerebellum" python -m client serve --host 127.0.0.1 --port 5016
```

在同一 checkout 构建控制台。每个进程占一个端口，无需运行前端开发服务器。

```sh
cd web
pnpm install --frozen-lockfile
pnpm build
```

在 `xr-cerebellum/` 目录用 `--web-dist "$PWD/web/dist"` 重启常驻 API，以同源方式提供页面，然后打开 http://127.0.0.1:5016。启动任务前在设置中选择或注册所需的 System0。重新构建 WebUI 不会重启任务，Client 仍持有任务。API-only 入口仅在显式给出 `--web-dist /absolute/path` 时同时托管 UI。

可用 `cerebellum/scripts/xrctl.py` 指向 Client API，直接检查或控制运行时。运行 `--help` 查看命令语法和操作员确认字段。

## 无 HTTP 的 Python 集成

```python
from client import ClientRuntime

client = ClientRuntime()
state = client.status()
description = client.describe(['run', 'system0'])
# Explicitly submit a valid RunRequest when execution is intended:
# payload, status = client.run(request, headers=control_headers)
# payload, status = client.control(control_envelope, headers=control_headers)
```

`run()` 与 POST /run 共用 actor 策略、控制锁、校验、当前适配器绑定、录制配置和启动确认。返回值为 `(payload, status)`。控制策略或锁失败会抛出 `ControlPlaneError`。嵌入应用必须在任务执行期间保持进程存活。句柄本身不启动 HTTP 或后台输入和观测读取。需要适配器订阅、发现重试或观测流时使用常驻 `serve`。

## 运行时职责

领域模块仍在 `platform/`，通过 `client.runtime` 注册的 `server` 别名访问共享宿主。注册别名不启动 HTTP，也不导入 `client.http_api`。兼容的 `server.Handler` 在访问时加载。SDK 和 HTTP 使用同一个进程级运行时，每个进程只支持一个实例。

平台用自身的 `cerebellum_robot` 和运动执行链。未来如果通过适配器集成 `x2robot_client`，须保留推理、动作派发及接管 epoch 的单一所有者。

## 回归检查

### 多个 System0 输入

所选 System0 仍是默认执行端。其他连接可订阅 RAP State。只提供 State 的设备（如控制器）无需 Motion 或相机。完整机器人也可提供输入，或被选为主端。

- `POST /system0/configure` 示例为 `{ "system0": "controller", "motion_addr": "host:50055", "role": "input", "input_targets": [{"instance_id": "input", "capability": "state"}], "input_rate_hz": 5 }`。
- `GET /system0/inputs` 返回可读能力、订阅、最新帧和连接状态。二进制样本显示字节数。
- `POST /system0/inputs/read` 接收 `{ "system0": "controller", "targets": [{"instance_id": "input", "capability": "state"}] }`，执行一次读取。图片使用 base64。
- `GET /system0/inputs/stream?system0=controller` 返回含完整样本的 NDJSON 快照，包括 base64 图片。这是最新帧转发。
- 设置 `input_targets: []` 停止订阅。`POST /system0/inputs/remove` 接收 `{ "system0": "controller" }` 以删除连接。移除当前所选机器人前先切换主端。

连接和订阅保存在 `system0-connections.json`，Client 重启后恢复。断开时丢弃旧帧并重连，停滞流标记 stale。来源标识包含 System0 ID 和 source ID，保留源时间戳和时钟 ID。跨机时钟同步需要另行确认。

接收输入不发送运动命令。远端遥操的输入映射在遥操激活路径处理。本地遥操沿用当前行为。

### 测试命令

```sh
python -m unittest discover -s cerebellum/client/tests -v
CEREBELLUM_SYSTEM0_LEGACY=1 python -m unittest discover -s cerebellum/platform/tests -v
cd web
pnpm test
pnpm typecheck
pnpm build
```

Client 集成测试以替身处理设备和 worker 操作，使用隔离的临时数据，在无机器人硬件时覆盖真实 HTTP 和 Python API。旧 Platform 套件用显式的旧版 System0 样本，默认发现测试覆盖该设置，并通过本地 gRPC 样本运行 Describe。

安装 XR Harness 核心服务后，在总仓根目录验证部署。使用安装时指定的站点配置。

```sh
./xr-harness doctor --config var/site.json
```

检查项见[部署指南](../../../DEPLOY.md#first-installation)。
