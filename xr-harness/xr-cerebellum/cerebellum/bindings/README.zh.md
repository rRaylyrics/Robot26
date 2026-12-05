# bindings/ —— XR Harness 通道层（L1.5 叶子包）

[English](README.md) | 中文

**唯一**允许出现厂商 topic/service 字面量的生产代码位置（另一处是
`../machine_profiles/*/bindings.yaml` 与 `../system0_registry.yaml` 的登记）。
其余模块只面对**规范通道**（`camera.front.rgb` / `arm.left.pose` / `gripper.right.cmd` …）。

分层：只允许被 L2（`motion/`）、L3（`platform/`）、`robot/` 工具集 import；
本包**不** import 它们（向下依赖纪律，`XR_HARNESS_ARCHITECTURE.md` §1）。

## 文件规划

| 文件 | 负责 | 现状 |
|---|---|---|
| `registry.py` | 能力规范 + 机器档案 + 规范通道的载入与校验（唯一入口） | ✅ M1 |
| `bus.py` | 通道访问唯一入口：`read / subscribe / write / snapshot / compare` | ✅ M1 |
| `transports.py` | 传输实现：ROS2 话题 / 进程内 / 厂商服务（M3）/ 假传输（CI） | ✅ M1 |
| `decoders.py` | **值规范化**：wire 消息 → 规范字段名（`pose`/`joints`/`wrench`/标量/手柄/图像） | ✅ M1 |
| `vendor_state.py` | `arm.*.pose/joints/wrench`、`gripper.*.opening`、`master_arm.*`、`master_gripper.*`；**两组出口**：`reader_topics()`（控制环读口 8 条）/ `state_topics()`（通道层视图 12 条） | ✅ M1 |
| `vendor_camera.py` | `camera.*.rgb` / `camera.face.depth`；**流名归一**（`front_rgb` → `camera_front`） | ✅ M2 |
| `frame_source.py` | **帧契约**：一套帧字段 + 取帧口（`CallableFrameSource` / `ChannelFrameSource`） | ✅ M2 |
| `vendor_input.py` | `input.joystick.*`、`master_gripper.*.trigger`（手柄/主臂扳机）；接管键默认话题的唯一来源 | ✅ M2 |
| `vendor_task.py` | `task.vendor`、`task.current_info`、`teleop.databridge_control`（**服务名**：任务/接管服务） | ✅ M3 |
| `vendor_record.py` | `record.bag`（厂商 RecorderAct **服务族**：6 服务 + 状态话题）、`log.bundle` | ✅ M3 |
| `vendor_telemetry.py` | `telemetry.host` / `.process` / `.storage`（厂商 system_monitor 三条话题；尊重 profile 的 `absent_channels`） | ✅ M3 |
| `profile_purity.py` | **层纯度门**：L2–L5 不许按机器档案 id 分支/查表、不许抢读 `XR_HARNESS_MACHINE`（AST 判定） | ✅ M4 |
| ~~`vendor_diag.py`~~ | **不需要**：诊断 tap 的通道名/载荷形态是它自己的产物契约，话题与消息类型从 `registry` 现成通道表取（`motion/teleop_diag.py` 里 16 条话题已迁出） | ✅ M2 |

`arm.*.pose_cmd` / `gripper.*.cmd` 等 **out** 通道没有独立 `vendor_*` 文件：它们按
档案里的绑定形态直接由 `bus.write()` 走 `transports.py`。

## 规范形状（`decoders.py`）

**消费方只认规范字段名**，厂商消息的嵌套结构不许外泄。形状由
`system0_registry.yaml` 的 `schema.fields` 定义，`decoders.CANONICAL_FIELDS` 是它的
可执行副本（测试逐字比对，改一边就红）：

```
pose            {"x","y","z","qx","qy","qz","qw"}
joints          {"pos": [...], "vel": [...], "cur": [...]}      # cur = 厂商 effort（电流）
wrench          {"fx","fy","fz","tx","ty","tz"}
gripper_opening float
trigger_value   float
joystick        {"joy_button","sw1","sw2","sw3","sw4","joystick_x"}
video.rgb/depth {"data": bytes, "format", "frame_id", "stamp_ms"}
```

两条容易踩的语义：**缺字段用 NaN 顶位、不删键**（键集合稳定，`value_equal()` 才能
抓"多给/少给字段"）；**NaN ≠ 0**（厂商用 NaN 表示"该轴无数据"，而 0 是合法位姿/全闭夹爪）。

## 相机流名（`vendor_camera.py`）

**流名只有一套**：`camera_front` / `camera_left` / `camera_right` / `depth`。相机话题
原先在两个文件里各写一遍（motion 的 `camera_hub` 与 robot 的 `ros2_views`），现在唯一
来源是机器档案，本模块只做映射：

```
camera.face.rgb  ↔ camera_front      camera.left.rgb  ↔ camera_left
camera.right.rgb ↔ camera_right      camera.face.depth ↔ depth
```

`face` ↔ `front` 是同一台相机的两种叫法（通道语法用实体名、流名用方位名），必须显式登记。
历史键名（`front_rgb` / `left_wrist_rgb` / `right_wrist_rgb` 以及裸 `front`/`left`/`right`）
**只允许出现在 `LEGACY_STREAM_ALIASES` 这一张表里**，消费方在边界上调
`canonical_stream()` 归一，进程内部一律规范流名；未知名字**原样返回**，由上层如实拒绝，
不在归一函数里静默吞掉。

**数据面只有规范名**（2026-09-17 已全仓归零，棘轮基线 0）：观测载荷 `stream_id`、
grounding 清单与提示词流名、WebUI 键、L4（`xr-harness`）视图标签都发 `camera_*`。
历史 grounding 清单（旧 `stream_id`）由 `platform/grounding.py` 的
`grounding_manifest()` 在**唯一读口**归一，仍然读得出来。

## 绑定的服务形式（"不论厂商怎么提供，都桥进同一套通道"）

一条绑定 = **一个规范通道走哪个接口**。形式由填了哪个字段决定（`registry.binding_form()`）：

| 形式 | 声明方式 | 传输实现 | 状态 |
|---|---|---|---|
| `topic` | `topic: /left_arm/end_pose`（+ `type:`） | `Ros2TopicTransport` | ✅ |
| `http` | `url: http://…`（+ `json_path:` / `method:` / `binary:`） | `HttpTransport` | ✅ |
| `service` | `service: /application/request/task_operation` | `GrpcServiceTransport` | ⏳ M3（现为占位，**不伪造值**） |
| `service_family` | `service_prefix: /bag_recorder` + `services: {act: recorder_act, …}`（+ `status_topic:`） | 调用方按解析出的名字自建客户端 | ✅ 服务名已档案化 |
| `tool` | `tool: robot_log` | 同上占位 | ⏳ M3 |
| `internal` | `owner: internal`（+ `adapter: mock`） | `CallableTransport` | ✅ |

纪律：

- **拼错即报错**：`topc:` / `ur:` 不会被静默当成"没有绑定"（`resolve_channels()` 的形式门）；
- **in 通道只接受 `topic`/`http`/`internal`**：裸 `service` 是一次请求一次应答，
  撑不起 200Hz 状态流，明确拒绝并给出替代写法；
- 换机器 = 换这条表里的**形式与地址**，通道名与能力契约不变
  （演练：`python3 bindings/tools/profile_drill.py`；它同时跑**层纯度门**
  `profile_purity.py`——`motion/ platform/ plugins/ robot/` 里只要出现
  "按机器 id 分支"或抢读 `XR_HARNESS_MACHINE`，演练就红。判据是 AST 而非 grep：
  `if machine_id == "desktop"` 命中，`if choice == "mock"`（录制后端同名不同义）
  不命中，注释/docstring 里提机器 id 也不算）。

## 帧契约（`frame_source.py`）

同一张图在四条链里原有四种载荷形状（motion proto / platform 观测载荷 / watcher 快照 /
robot 视图映射），"加一路相机要改四处、换机器要对四遍"。现在帧字段只有一套：

```
frames[stream] = {data: bytes, format: str, frame_id: str,
                  timestamp_unix_ms: int, timestamp_source: "header"|"fallback"|""}
stream ∈ camera_front / camera_left / camera_right / depth
```

- `normalize_frame()`：任何一帧 → 规范帧，**键集合恒等于 `FRAME_FIELDS`**（缺字段填
  默认值，不删键——键稳定，消费方不用到处 `getattr`）；历史字段名（`base64` /
  `media_type` / `stamp_ms`）只在入口认，出口只吐规范名。
- `normalize_frames()`：认全四种形状（`{stream: bytes}` / `{"rgb": {...}, "depth": ...}` /
  `{"images": [{stream_id, ...}]}` / `{"views": {...}}`），流名归一到规范名。**顶层只认
  规范/历史流名**（`observation_id`/`error` 这类元信息不会被当成帧）；嵌套容器里每条都是
  明确的流，未知名原样保留。
- `rgb_views()`：三路 RGB 字节映射，键序固定 front→left→right，缺路即抛。
- 两种帧源：`CallableFrameSource(fn)`（**生产首选**，包装现成的取帧函数）与
  `ChannelFrameSource(bus)`（走通道层，受 `CEREBELLUM_BUS_CAMERA` 开关控制）。

**全系统只有一个 ROS2 相机订阅点**：motion 的 `camera_hub`。其余进程（platform /
watcher / robot 工具集）都是它的客户端（motion GetObs），各自用
`CallableFrameSource`/`normalize_frames()` 得到同一套帧字段。直连 ROS2 的
`Ros2CameraProvider` 退为**显式注入**的退路。

## 相机流名的兼容边界（给改 L3/L4 的人）

| 位置 | 该写什么 |
|---|---|
| 通道层登记表 `LEGACY_STREAM_ALIASES` | 旧名 → 规范名的映射（唯一） |
| 落盘清单 / 接口载荷 / 提示词 / WebUI / L4 标签 | **规范名** |
| 读别人写的旧数据 | 先 `canonical_stream()` 再判断，未知名字原样上抛 |
| 兼容测试（`platform/tests/test_stream_naming.py`） | 旧拼写样本（扫描器白名单里的唯一一条） |

## 状态通道的两组出口（别混用：混用会让 motion 起不来）

`vendor_state.py` 里 12 条状态通道按**消费方**分两组，这条界线是 2026-09-17 用一次
生产事故换来的（`docs/BINDINGS_MIGRATION.md` §9.11）：

| 出口 | 条数 | 内容 | 谁能用 |
|---|---|---|---|
| `reader_topics()` | **8** | 左右臂位姿/关节/力 + 夹爪开合（`CONTROL_STATE_CHANNELS`） | **`Ros2StateReader`**：控制环读口，缺一条就不该起 |
| `state_topics()` | **12** | 上面 8 条 + 主臂/主夹爪遥操输入镜像（`MASTER_STATE_CHANNELS`） | 通道层：通道表、真机审计、总线 |

`Ros2StateReader` 只接受这 8 个键（**多一条也拒**，构造即报错）：多出来的通道会被
一起等待并判新鲜，而真机当前 build 不发布主臂话题 ⇒ 15 s 后超时，整个 motion 起不来。

## 用法（消费方只碰总线）

```python
from bindings import open_bus

with open_bus() as bus:                       # XR_HARNESS_MACHINE 选档案
    pose = bus.read("arm.left.pose").value    # 规范形状：{"x":..,"qw":..}
    bus.write("arm.right.pose_cmd", value)    # out 通道；只读通道会明确报错
    bus.compare("arm.left.pose", legacy)      # shadow 双跑记账（D4）
    ok, problems = bus.shadow_ok()            # 能不能切 on（零比对不算达标）
```

族开关：`CEREBELLUM_BUS_<FAMILY>=off|shadow|on`（族名见 `bus.FAMILIES`；缺省 `off`）。

**比对语义（真机实测后固定，2026-09-17）**：

- 每拍读数带**传输层的头戳**（`ChannelReading.timestamp_unix_ms`）——时刻是元数据，
  不塞进通道值（值形状由 schema 定）；
- `compare()` 先比头戳：不同 ⇒ `skew`（不同拍，不计偏差、也不计匹配）；
- 头戳相同 ⇒ 比数值，容差按 **实测一拍抖动**（`_TOLERANCE_BY_KIND`：pose 5e-4 /
  joints 0.1 / wrench 0.5 / gripper 5e-3）。为什么不是 1e-6：真机 350Hz 下毫秒戳会撞，
  "同戳"不等于"同一条消息"；
- `shadow_ok(min_matched=N)` 按**同拍比对次数**判，`skew` 单独报——"没比过"不算达标。

## 三份事实，禁止互相复制

1. `../system0_registry.yaml` —— **通道规范**：方向 / kind / schema / 速率 / 唯一 writer / consumers；
2. `../machine_profiles/capabilities.yaml` —— **能力契约**：每个能力由哪些通道构成、每条通道扮演
   什么角色（provides / requires / actions / events）、载荷字段 / 单位 / 范围 / 语义
   （结构参照 W3C WoT Thing Description 的 Interaction Affordances、Matter/Zigbee cluster、
   SmartThings capability、AsyncAPI / ROS 2 类型）；
3. `../machine_profiles/<id>/` —— **某台机器的声明与绑定**（`profile.yaml` 声明能力，
   `bindings.yaml` 把该能力的通道接到厂商 topic/service 或 `owner: internal` 的内部适配器）。

## 真机审计（`tools/graph_audit.py`）

新机器接入**必跑**：把每一族的声明与真机 ROS2 图上实际存在的话题/服务逐条对照。

```bash
python3 bindings/tools/graph_audit.py            # 全部族（缺声明即退出码非 0）
python3 bindings/tools/graph_audit.py --family camera
```

为什么必要：绑定表里写错一个字母，消费者就永远"没有数据"且**不会有任何报错**
（订阅不存在的话题在 DDS 里合法）。真机首跑就抓到两条声明在这台机器上不存在。

声明有**三态**：接上了 / `planned`（以后会有）/ `absent`（这台机器确实没有，
写进 profile 的 `absent_channels` 并给出原因）——absent 压过一切绑定。

## 自测

> 迁移期的 `deploy/gate.sh` 六步门与 `upstream/` 棘轮已随战役收官（违规归零，
> 2026-09-17）于 **2026-10-08 拆除**（门禁在 xr-harness 元仓，一并删除）；历史验收
> 记录见 `../docs/BINDINGS_MIGRATION.md`。幸存的等价自测：

```bash
cd xr-cerebellum/cerebellum
python -m pytest bindings/tests plugins/tests platform/tests/test_system0_profiles.py \
  motion/tests/test_adapter_conformance.py
python3 bindings/tools/profile_drill.py   # 换机器演练（mock/desktop/gateway-http 轮换）
```

## 接一台新机器

见 `../docs/BINDINGS_MIGRATION.md` 的「新机型接入 6 步」：声明能力 → 填绑定 →
跑自测 → 起容器看 `/system0` 自检（逐能力 pass/warn）→ shadow 双跑 → 切 on。
