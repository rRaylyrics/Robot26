# motion/ — 运动控制服务

[English](README.md) | 中文

小脑平台的**运动控制服务**：gRPC `:50054`，直连厂商 SDK（`:50051`，模式/心跳/状态）并驱动 ROS2 轨迹话题（笛卡尔 `pose_cmd` + 夹爪 controller），对外提供动作执行、状态/观测读取、录制回放与急停。

- 来源：上游 `robocontrol_rpc` 仓库（见 [VENDOR_SOURCES.md](../../docs/reference/VENDOR_SOURCES.md)），本项目维护版包含 gripper 走 ROS2 话题、控制会话空闲保活、状态读回缓存等修改；
- 协议：同一 `:50054` 同时注册新版 `cerebellum.motion.v1.CerebellumMotion`
  和兼容版 `robocontrol.rpc.v1.RobocontrolService`；二者共用一个 controller、
  backend、动作锁、Recorder、Replay 和 SDK heartbeat；
- 兼容协议以 `robocontrol_service.proto` 为准：无 lease，保留
  `ExecuteActionChunk.desktop_compat`。兼容层只转换 protobuf，不启动旧的逐点
  SDK `SetEndPose` 后端；
- 构建镜像时，`generate_proto.sh` 会同时重新生成两份协议的 stub；
- 上游原始操作手册保留在 [`使用手册.md`](使用手册.md)（其内的路径为上游环境描述，仅作历史参考）。

环境变量（统一 `CEREBELLUM_*` 前缀）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `CEREBELLUM_MOTION_PORT` | `50054` | gRPC 监听端口 |
| `CEREBELLUM_MOTION_BACKEND` | 空（**由档案决定**） | 执行适配器**显式覆盖**（vendor_sdk / mock / robocontrol）；不设则用机器档案 `actuator.adapter`——见下文「执行适配器」 |
| `CEREBELLUM_VENDOR_SDK_ADDR` | `127.0.0.1:50051` | 厂商 SDK 地址 |
| `CEREBELLUM_MOTION_CONFIG` | `config.json` | SafetyConfig 路径 |
| `CEREBELLUM_MOTION_PYTHON` | `python3` | Python 解释器 |
| `CEREBELLUM_MOTION_LOG_PATH` | 空 | 日志路径 |
| `CEREBELLUM_MOTION_CONTROL_GRACE_S` | `5.0` | chunk 间控制会话空闲保活 |
| `CEREBELLUM_MOTION_IDLE_KEEPALIVE_S` | `600` | 空闲宽限到期后的「热待机」窗口：不退 SDK 会话，只退主臂镜像，下一次开始直接复用活会话（省掉厂商 0.02–10s 的模式切换）；`0` = 立刻归还控制权 |
| `CEREBELLUM_MOTION_ACTIVATION_TIMEOUT_S` | `12` | 激活期 RPC（心跳 / SetWorkMode / SetManipulatorControlMode）的专属 deadline。厂商自己的 task operation 超时是 10s，用通用的 3s 会在厂商还在切模式时先判 DEADLINE_EXCEEDED，白丢一个 cycle |
| `CEREBELLUM_MOTION_ACTIVATION_RETRY_DELAY_S` | `2.0` | 激活期瞬态重试的退避基数（第 n 次退避 n×基数）。必须 ≥ 厂商一次模式切换耗时，否则重发只在它串行队列里排队 |
| `CEREBELLUM_MOTION_ARM_COMMAND_TRANSPORT` | `ros_topic` | 末端轨迹传输；部署固定为 ROS2 topic |

### 遥操 / 接管桥（`backend/teleop_mixin.py`）

执行通路默认 `databridge`（厂商一致）：`_takeover_bridge_begin` 以
`publish=False` 建立，只订阅主臂位姿/扳机，不建任何指令发布器、不启夹爪线程；
`_takeover_direct_start` 在切到 `ENDPOSE_TELEOP` 后调用
`/databridge/enable_control(true)` 把双臂与夹爪交给厂商直通，并在 1s 打点里
用「主臂在动 vs 从臂实际没动」做存活观察（打点前缀 `通路厂商databridge`）。
`enable_control` 调用失败时**同一次接管内回落小脑桥**（重建带发布器的桥并关
databridge），不留「臂无人驱动」。需要软离合/反转时置
`CEREBELLUM_MOTION_TAKEOVER_ACTUATOR=bridge`。

| 变量 | 默认 | 说明 |
|---|---|---|
| `CEREBELLUM_MOTION_TAKEOVER_ACTUATOR` | 空（由档案 `actuator.takeover_actuator` 决定，兜底 `databridge`） | 接管/纯遥操的执行通路。`databridge` = **与厂商 webUI 遥操模式完全一致**：打开 `/databridge/enable_control`，双臂+夹爪整条走厂商 databridge 的进程内 C++ 直通，小脑桥只订阅不发布（无软离合、System0 抓夹反转不生效）；`bridge` = 小脑桥自己转发（旧行为，保留软离合与反转开关）。下一次接管生效，可写进站点 `deploy.env` |
| `CEREBELLUM_MOTION_PURE_DIRECT` | `1` | 纯人工遥操（主臂）是否走小脑入口（不发厂商 PURE）；`0` 回落厂商 PURE 任务（会强制 ALL_HOMING）。与上面的执行通路正交 |
| `CEREBELLUM_MOTION_TELEOP_MODE` | `1` | 厂商 PURE 路径的 `tele_mode`（1=主臂关节控制，2=主臂末端位姿控制） |
| `CEREBELLUM_MOTION_TELEOPERATOR` | `1` | 遥操器类型（1=主臂；非 1 走厂商 PURE） |
| `CEREBELLUM_MOTION_TELEOP_ALIGN_S` | `1.0` | 接管前主臂映射对齐窗口；`0` 关闭 |
| `CEREBELLUM_MOTION_TAKEOVER_BRIDGE_HZ` | `160` | 桥的看门狗/夹爪线程节拍（位姿主路径是回调内直发，不受此限） |
| `CEREBELLUM_MOTION_TAKEOVER_WATCHDOG_FACTOR` | `3.0` | 看门狗窗口 = max(1.5×桥周期, 本值×实测主臂周期)，上限 100ms。主臂 100Hz 时旧固定阈值会每帧误判停流、多发重复帧（2026-09-17 修） |
| `CEREBELLUM_MOTION_TAKEOVER_GRIPPER_PICKUP_TOLERANCE_PERCENT` | `5.0` | 夹爪软离合匹配死区（±%）；命中在扳机回调内即时判定 |
| `CEREBELLUM_MOTION_TAKEOVER_SHAPE_V_MAX` | `0.0` | 位姿速度整形上限（m/s）；`0` = 关闭（默认对齐厂商直通语义） |
| `CEREBELLUM_MOTION_TAKEOVER_SHAPE_W_MAX_DEG` | `180` | 姿态角速度整形上限（deg/s）；`V_MAX=0` 时整体关闭 |
| `CEREBELLUM_MOTION_G_GRIPPER_JOY_SPLIT` | `0.8` | G 夹爪扳机→开度的分段曲线拐点（厂商 desktop 配置为 0.7，实测后定） |
| `CEREBELLUM_MOTION_TELEOP_DIAG` | 代码默认开，可由运行环境显式关闭 | 遥操诊断录制（`teleop_diag.py`）；`0` 关闭。**默认关是拿数据换来的**：它在遥操会话里订 15 条高频通道 → JSONL，实测瞬时吃 **46.8%** 一个核，满载机上把厂商相机/推流挤下去（2026-09-17 现场：相机墙 30 → 5 → 1 fps，见 `docs/BINDINGS_MIGRATION.md` §9.13）。要抓逐拍 trace 时显式开一次 |
| `CEREBELLUM_MOTION_TELEOP_DIAG_DIR` | `/data/cerebellum/teleop-diag` | 诊断 JSONL 目录（不可写时回落模块目录） |
| `CEREBELLUM_MOTION_TELEOP_DIAG_MAX_MB` | `512` | 单文件上限，超限只停录制不停遥操 |
| `CEREBELLUM_MOTION_TELEOP_DIAG_CHANNELS` | 全部（减 wrench） | 通道白名单，逗号分隔 |

**调度优先级跟着"谁在驱动机械臂"走**（2026-09-17）：启动时 `_apply_control_priority()`
按机器档案的接管通路决定 nice——

* `bridge`（我们自己驱动）→ **nice -5**：2026-09-11 的保证（满载时 160Hz 位姿发布不被
  相机/浏览器等 nice 0 负载挤掉帧）必须保留；
* `databridge`（**厂商**驱动，我们只订阅不发布）→ **nice 0**：我们的观测线程
  （状态读口 ~1540 msg/s、相机 hub、诊断录制）没有理由优先于**真正在控制**的厂商栈与
  视频链。倒挂的代价实测过：快速遥操时相机墙 30 → 5 → 1 fps（§9.13）。

站点可用 `CEREBELLUM_MOTION_CONTROL_NICE` 显式覆盖（正数 = 继续让位）。

### 状态话题来源（通道层，2026-09-17 M1）

状态读口（`backend/core.Ros2StateReader`）**不再自带厂商话题字面量**：8 条从臂状态话题
由 `bindings/vendor_state.state_topics()` 从机器档案
（`machine_profiles/<id>/bindings.yaml`）解析后注入；缺任一必需话题即拒绝构造
（订错话题比起不来危险得多）。同一份解析结果也供通道总线使用——两种读法不许各有
一份话题表。

- 换机器 / 换话题：只改 `machine_profiles/<id>/bindings.yaml`，motion 代码零改动；
- **相机话题与帧字段同源**（M2 2026-09-17）：`camera_hub.DEFAULT_CAMERA_TOPICS` 与 robot
  工具集 `ros2_views.DEFAULT_CAMERA_TOPICS` 都解析自 `bindings/vendor_camera.py`；
  流名统一 `camera_front/left/right` + `depth`，历史键名（`front_rgb` 等）只在
  `LEGACY_STREAM_ALIASES` 里，边界上用 `canonical_stream()` 归一；
- **本进程的 `camera_hub` 是全系统唯一的 ROS2 相机订阅点**：platform / watcher /
  robot 工具集都通过 motion GetObs 做它的客户端，各自用
  `bindings/frame_source.normalize_frames()` 得到同一套帧字段
  （`data/format/frame_id/timestamp_unix_ms/timestamp_source`）；
- 新增状态通道：先在 `system0_registry.yaml` 登记通道，再到
  `bindings/vendor_state.py` 的 `STATE_CHANNELS` 加映射（漏了会明确报错）；
- **通道值都是规范形状**（由 `bindings/decoders.py` 按规范 `schema.fields` 规范化）：
  `pose → {x,y,z,qx..qw}`、`joints → {pos,vel,cur}`、`wrench → {fx..tz}`；
  缺字段用 NaN 顶位、不删键，NaN ≠ 0；
- 容器启动会打一行 `[channel-layer] machine=… bus_modes=…` 加状态通道表
  （通道 / kind / rate / 话题），换机器时先看这几行；
- 通道总线（`bindings/bus.py`）按族开关启用：
  `CEREBELLUM_BUS_STATE=off|shadow|on`（缺省 `off`，不改变现有行为）；
  `shadow` 下 `backend/state_shadow.py` 每拍把 `RobotStateData` 交给
  `bus.compare()` 记账（只读只比对，异常一律吞掉，绝不影响状态读口），
  `bus.shadow_ok()` 为真才切 `on`；`[state-shadow] mode=… 比对 N 拍 偏差 M` 每 5s 一行。
  比对语义（2026-09-17 真机实测后重做）：**头戳是传输层元数据**，两端头戳不同记
  `skew`（不同拍，不算偏差）；头戳相同才比数值，容差用**实测一拍抖动**（pose 5e-4 /
  joints 0.1 / wrench 0.5 / gripper 5e-3）——真机 350Hz 下毫秒戳会撞，"同戳"不等价于
  "同一条消息"。真机演练结果：8 通道同拍一致 2104、偏差 0、读失败 0、`shadow_ok=True`。

### 执行适配器（`backend/adapters/`，M3 第一片）

**`profile.yaml` 的 `actuator` 是权威默认值**，环境变量/命令行是显式覆盖：

```
--backend <name>  >  CEREBELLUM_MOTION_BACKEND  >  machine_profiles/<id>/profile.yaml 的 actuator.adapter
```

- 解析唯一入口 `backend/adapters.resolve_adapter_name()`，每一步都打印"选了谁、来源是什么"；
- 未注册 / 未实现 / `adapter_status: planned` 的适配器**明确报错**——绝不悄悄换成
  `vendor_sdk`（此前的启动脚本无条件传 `--backend vendor_sdk`，档案声明等于废纸）；
- 档案读不到时不拒绝启动（厂商栈仍是现实），但会打印一行 `[adapters] 读机器档案失败…`；
- 已注册：`vendor_sdk`（现网）/ `mock`（CI、无硬件）/ `robocontrol`（兼容）/
  `http_gateway`（**planned**，M3 交付物）；
- 接管通路同理：`takeover_actuator_name()`（环境 > 档案 `actuator.takeover_actuator` >
  `databridge`），非法值报错，解析失败退回 databridge（与厂商一致的安全侧）。

换机器：`XR_HARNESS_MACHINE=<id>` 一行即可，执行适配器随之切换。
门禁 6/6（`motion/tests/test_adapter_conformance.py`）守这三条不变式。

### 跟手度工具链

- **遥操诊断 tap（`teleop_diag.py`）的通道表也来自机器档案**：诊断通道名与载荷形态是
  产物契约（JSONL 里按名字读），话题/消息类型从档案解析；本机没有 ROS2 话题的通道
  会跳过并在 meta/日志里说明原因。加 wire type 到档案即可新增可录通道，工具零改动。
- `tools/teleop_native_probe.sh` —— 厂商原生遥操通路**只读**探针（阶段 0）：采集话题字面量、
  发布者数量、QoS、频率、实际 `tele_mode`、控制器与 databridge 日志。用法与判定见
  [历史说明已归档；当前开发规范](../../docs/development.md) §9。
- `tools/teleop_ab.py` —— 拿两份 `teleop_diag` 录制做 A/B 跟手度对比（指令年龄、跟手/执行误差、
  重复帧比例、夹爪接通延迟…）并给出 PASS/FAIL：
  `python3 tools/teleop_ab.py vendor.jsonl ours.jsonl --label-a 厂商 --label-b 我们`。

> 两侧通路的逐项对照、差异清单（D0–D6）与实测决策树：见
> [历史说明已归档；当前开发规范](../../docs/development.md)。

运动数据面统一采用 ROS2：末端轨迹发布到左右 Cartesian controller 的
`pose_cmd`，夹爪发布到 gripper controller。SDK Server `:50051` 只用于启动 SDK
task、切换 SDK/END_POSE 模式和维持 heartbeat/watchdog，不承载兼容 RPC 的逐点轨迹。
