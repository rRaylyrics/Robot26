# 全局 native 执行/观测上下文 v1（最小设计）

- 状态（2026-11-14 用户定调，后续修订）：控制台的「下一任务执行设备」已删除；唯一能改执行设备的是 System0 面板的主从切换。本文 P3a 的 next-task 选择不再作为 run/观测/录制的默认目标（`_native_context_default_machine_id()` 恒返回 None），余下 resolver/store/API 仅作兼容保留，不再有 UI 入口。
- 状态（2026-11-14 源码复核）：resolver、next-task store/API、MCP 与独立录像目标 pin、P3a Run admission 已实现；P3b motion/observation 路由和全局 native UI 尚未完成。当前由 Codex 直接开发验证，不默认委派外部审查。
- 源树：`.worktrees/platform-rap-v3-20261112`，base `b9bae96da0946092f7aad1b379859a8d39dfde60`。
- 工作树：`.worktrees/platform-v3-global-native-context-20261113`，分支 `work/platform-v3-global-native-context-20261113`。
- 目标：已注册 RAP native 的**全局执行/观测上下文**，不是现详情页的 local target；状态、相机实际 0/1/3、环境、录制默认目标都跟 `selectedContext`。
- 非目标：不重做 bimanual、不造通用机器人框架、不新增 motion 数值限制、不用切换/选择触发运动或 Stop。

## 1. 已确认事实与边界

下表是原设计时的历史基线，不是当前在线清单；当前 H 按明确要求保持关闭。

| 机器 | dev | cap | 本轮用途 |
|---|---:|---:|---|
| Desktop | 12 | 31 | 真实接口，可只读 E2E |
| G | 10 | 26 | 真实接口，可只读 E2E |
| Robo | 12 | 9 | 真实接口，可只读 E2E |
| 第四台 | 10 | 26 | H 本轮注册，只读 E2E |
| G1 | 15 | 7 cap / 12 effort | 待 final publish；仅设计实例，不作 fixture 验收 |

- `system0_registry.yaml` 的 `connections` 是注册事实；`Registry.probe()` 已做深拷贝、`fetch_descriptor()` 和 `validate_descriptor()`，返回含 `descriptor`（native_view）、`connection` 的快照。
- 现 `system0.json` 持久化 `system0`、`gripper_reverse`、`scene_by_system0`、`master/slave`、`provider`、`updated_at`；`_system0_snapshot()` 由当前 `selected` 派生 `execution=slave`、相机、VLA 选项。
- 现 Home 用显式 `machine_id` + `registry.connections` + `probe()`（`_registered_home_target`）；MCP `rap.call` 只有显式 `machine_id` 才走 native alias。
- 原设计时 G/Robo 的“从端”选项受 bimanual 匹配门限制；当前 G/R5 与单臂 Franka 已完成分别验证。UR 的原生关节入口可用，全局执行上下文仍待接通，不能伪造双臂模型兼容。

## 2. 根契约：纯 resolver（录制作者等待的 C 基础）

新增 `cerebellum/platform/data_sources/registered_targets.py`：

```python
def resolve_registered_target(registry, machine_id, *, fetch_descriptor=fetch_descriptor) -> RegisteredTarget
```

```python
@dataclass(frozen=True)
class RegisteredTarget:
    machine_id: str
    runtime_id: str                  # Describe 的真实 opaque runtime_id，不是软件 SHA
    connection: Mapping[str, Any]    # 递归只读视图，非注册表引用
    profile: Mapping[str, Any]       # probe 快照，含 descriptor/native_view
    endpoints: Mapping[str, str]     # rap_addr=原 motion_addr；observation/media 仅原声明
    pin: Mapping[str, Any]           # machine_id,runtime_id,rap_addr,provider_fingerprint?,source_epoch
```

规则：

- 纯模块：只依赖 stdlib、`system0_registry` 的校验/describe 辅助；**不导入** server/runtime，不读 global selection，不要求 Home。
- `machine_id` 非字符串/空白 → `invalid_machine_id` 400；注册表无此 ID → `unknown_machine_id` 404；probe/Describe 失败或无 `runtime_id` → `source_unavailable` 503。错误类带 `status/code/message`，调用方只做映射。
- **冻结不等于内嵌不可变**：`frozen=True` 只阻止字段重绑定，dict/list 仍可改。resolver 构造时递归冻结内嵌容器（`MappingProxyType` + tuple），或对每个 caller 深拷贝隔离；不能把内部 Mapping 直接交给会改写的调用方。`public_target()` 每次返回新的 plain dict。
- `profile` 保存 Describe 快照；`endpoints.rap_addr` 取原 `motion_addr`；`observation/media` 只在连接显式声明 `media_stream_base` 时出现，不推断端口。
- `pin.provider_fingerprint` 仅在 provider-owned 行且现成 marker 可用时带上；`pin.source_epoch` v1 恒为 `null`（未知），绝不造 epoch。
- `public_target(target)` / `pin` 只含公开执行身份与计数，**不回** secret、header、token、URL 凭据；媒体只暴露声明事实，不回原始地址串。
- 调用方 start 时若无显式 `machine_id`，先从 active execution context 取 ID，再 resolve；Run/Recorder 持有 snapshot，循环内不再读 global。
- resolver 不做 Home 检查；Home 是独立 wrapper，resolve 之后再验证 `return_home` 能力。

## 3. Context schema / API / 持久化

在 `system0.json` **additive** 增加，旧 JSON 无此键完全兼容：

```json
"native_context": {
  "schema_version": 1,
  "mode": "native",
  "selected_machine_id": "desktop-…",
  "revision": 7,
  "updated_at": 1760000000.0
}
```

- `mode` 显式二选一：`native` / `legacy_bimanual`。**无 `native_context` 时按 `legacy_bimanual` 处理**，旧 JSON 行为不变。
- 只写 `native_context`，绝不覆盖 `system0`、`master/slave`、`provider`；老主从保存和兼容性门原样保留。
- `mode=legacy_bimanual` 时原 `system0`/master/slave 路径生效，`selected_machine_id` 即使存在也不参与解析；切回 legacy 默认同时清空 `selected_machine_id`，并 `revision+1`，不会“回不去”。
- 未建立 native 选择时**不自动选 Desktop**、不回退默认机；`mode=native` 但 ID 失效/坏 ID 时保留 ID + `selection_error`，fail closed。
- `revision` 每次成功选择/切 mode/清除 +1，作为 UI 与 inflight 丢弃依据；写接口支持 `expected_revision` CAS，冲突 409。

API（`system_mixin.py` / `get_dispatch_mixin.py`）：

| 方法 | 路径 | 行为 |
|---|---|---|
| GET | `/system0/context` | `{ok, scope:"next_task", mode, revision, next_machine_id, next_target: public_target|null, pin, source_epoch, selection_error}` |
| POST | `/system0/context/select` | body `{machine_id, expected_revision?}`；只写 native_context，不发运动/Stop/激活 |
| POST | `/system0/context/clear` | body `{expected_revision?}`；切回 legacy 并清 native 选择，不发运动/Stop |
| GET | `/system0/machines` | 保持清单；native 资格=已注册 executor，不看 master/slave 匹配 |

服务器现无通用 PUT/DELETE handler；选择/清除沿用既有 POST 分发。响应只描述**下一任务**，不伪造当前 active pin。

MCP：`rap.call` 的显式 `machine_id` 走同一 resolver，响应附 `target`（public）与 `pin`；不新增可发运动的 MCP 选择接口。选择/模式切换 API 只写状态。

Root recorder accessor：`domains.native_context.default_native_machine_id(record)`（legacy 返回 None，非法配置抛错）与 `read_default_native_machine_id(path)`（读最新文件）。调用方显式 ID 仍最高优先级；本阶段不接 Run/录制 pin。

## 4. 选择、pin 与 owner

- **选择设备是下一任务默认目标，不是 motion**；选择本身不调用 motion、不 Stop、不新增数值限制。
- 优先级：请求显式 `machine_id`（one-shot，不改 mode） > `mode=native` 的 `selected_machine_id` > `mode=legacy_bimanual` 的老 bimanual `system0`。都没有则 native 路径 409 `native_context_required`，不猜机。
- **当前执行/录制严格 pin**：Run 在 `_submit_run_unlocked` 锁内 resolve 一次并写 run 元数据；Recorder 在开始时独立 resolve 一次；motion loop/观测/Home 只读各自 snapshot，不重读 global。
- **允许下一任务选择**：Run/录制期间 UI 可浏览并选择下一 context；只改 `native_context`，不改变当前 Run/Recorder 的 pin。UI 分别显示“当前执行目标”和“下一任务选择”。
- 只有真实 start/write 沿既有 owner/lifecycle 约束（`_run_lock`、`_active`、teleop/recording owner）；**不新增 selection busy 409**。
- **无 pin 调用点先审计后改**：当前仍读 global/`_system0_selected_id()` 的入口包括 Run admission、motion loop、observation、Home、teleop、MCP `rap.call`、录制 reader（另一树）。P0 只交付 resolver；P1+ 必须逐点切到 snapshot 后才可宣称支持，不能让旧 Run 读新 global。
- Home 是额外 wrapper：resolve 后验证 `return_home`；Robo/G1 无 Home 仍可解析、选中、录制。
- 不用默认 Stop 换型；Stop 仍只由显式安全/停止入口触发。

## 5. Native observation envelope

从真实 cap read 与声明的 camera/env 产出，不转假 Unified 14D：

```json
{
  "context": {"machine_id": "...", "runtime_id": "...", "revision": 7},
  "state": {"present": true, "capabilities": []},
  "cameras": [{"id": "camera.front", "kind": "rgb", "source": "rap-rgb|mjpeg|whep"}],
  "environment": {},
  "unsupported": ["gripper.joint"],
  "stale": false
}
```

- 状态/媒体全局上下文必须真实复用 `RegisteredTarget.profile` 与声明 endpoint，不另造 local target。
- 实际 0/1/3 相机如实输出；0 相机时 `cameras: []`，并按 `(machine_id, revision)` 清旧图，不保留上一台画面。
- 真实 RGB Read 成功即可显示快照（`source=rap-rgb`）；**不因没有 WHEP 就报 camera 缺**。WHEP 只是可选 live transport，MJPEG 是可选 live fallback；只有 live 与 Read 都不可用才进 `unsupported`。
- 未声明/读不到的字段进 `unsupported` 或明确空值；**不补零、不拼 14D、不造 left/right 语义**。未知 model 不要求 `trajectory.target_groups`，也不要求 14D 观测。
- inflight 响应携带 `context_revision` + `runtime_id`；客户端只接受与当前选择一致者，旧响应直接丢。
- 状态/相机/环境/录制默认目标都从 `selectedContext` 派生，而非详情页 local target。

## 6. Run / VLA / teleop 兼容门

- Native Run/VLA 仅按真实 compatible application profile / schema / frame / 单位契约开放；VLA 选项沿用 `system0_vla_options(selected)` 与 `supports_vla()`。
- 未知 model 不得用 `trajectory.target_groups`、14D 或 left/right 假设补齐；没有声明就是 unsupported。
- 无 VLA 兼容声明 → 禁 Run/VLA，并在 UI 给出缺声明原因；不造零观测凑输入。
- teleop 只开放 descriptor 声明的模式与通道；bimanual 的 master/slave 选择保持独立。
- SDK 未声明额外 motion limits 时允许 delegate SDK；不重新强制平台数值限制；已有 descriptor 限值照旧。

## 7. UI 边界

- 新增 `web/src/nativeContext.ts`（store）与 `NativeContextBar.vue`（全局选择/状态/revision/mode），独立于 `System0Panel` 的 roleSelector。
- 提供显式“Native / 旧 bimanual”切换；使用现有 POST `/system0/context/select` 与 `/system0/context/clear`，回到原 master/slave 面板，不靠清 localStorage 才能回旧模式。
- 页面并列显示“当前执行/录制目标（pin）”与“下一任务选择（可改）”；选择下一任务不触发 Run、VLA、teleop、Home 或 Stop。
- `NativeReadonlyPanel.vue` 消费 public target + pin；详情只读，不成为全局选择源。
- bimanual 面板的 master/slave 保留；G/Robo 从端 disabled 不参与 native 资格判断。
- 409 只保留给真实 start/write 的既有 owner/lifecycle 冲突，不用于选择。

## 8. 实现阶段与精确边界

| 阶段 | 文件/函数 | 内容 |
|---|---|---|
| P0 | `data_sources/registered_targets.py` 新增 | 冻结 target、递归只读/深隔离、resolver、错误、public 投影；纯单测（parent 已单独授权） |
| P1 | `domains/native_context.py` 新增；`domains/system0.py` `_load_system0`/`_system0_snapshot` | mode/revision/CAS；legacy 回退；旧 JSON 原样；不覆盖 master/slave |
| P2 | `routes/system_mixin.py`、`routes/get_dispatch_mixin.py` | GET context；POST select/clear；只读/只写状态 |
| P3 | `client/runtime.py` `_submit_run_unlocked`、`_registered_home_target`、`_teleop_start`；`domains/rap.py` `_rap_call_payload` | start 时 resolve 一次并 pin；无 pin 调用点逐项迁移；不新增 selection busy |
| P4 | `observations/native_envelope.py` 新增；`NativeReadonlyPanel.vue`、`api.ts` | 真实 RGB Read 快照、0/1/3 清旧、revision 丢旧、媒体诚实降级 |
| P5 | `web/src/nativeContext.ts`、`NativeContextBar.vue`；`System0Panel.vue` 接线 | 当前/下一任务双显示、mode 切换；bimanual 不动 |
| P6 | 录制树（另一 root 树）只消费 `pin` 契约 | 本文不写录制实现；契约版本随 resolver 冻结 |

当前实现边界：

- `domains/rap.py` 在动作创建时 resolve 并 pin；既有 operation 查询/取消不随下一任务选择改变目标。
- `independent_recording.py` 在 start 时冻结独立 target/pin；显式 machine_id 优先，下一 context 不切走已有录制。
- `domains/run_admission.py` 解析一次 native 默认目标，检查模型契约，并用 resolver 冻结画像、地址和媒体入口；模型后端按该画像匹配。健康 native 目标不依赖旧主从选择是否有效。模型/观察不要求注册主端；人工遥操和跟随仍必须有真实输入能力。
- 已有执行路径在 admission 深拷贝 profile，并一次解析 motion/media 地址；仿真 reset、GetState 预检（含一次断线重建）、worker 预留、录制和 launcher 复用该地址。launcher 的 RTC 判定与 run.json 的 System0 身份使用受理快照；空执行地址明确拒绝，不走 motion_client 的默认 Desktop 端口。`test_run_endpoint_snapshot.py` 覆盖受理期间注册信息改变和重试期间下一选择改变。
- 活动任务发布 `RunSource`（递归只读 profile、固定 motion/media），与任务一起清理。常驻状态、媒体声明、System0执行画像、共享/独立观测以及停止请求均捕获该对象；停止哨兵让任务退出后仍使用原地址。缓存 key 保留前两项机器/地址的已有消费者契约，任务身份只进入第三项标记；它不冒充设备源 epoch。运行期间下一 native 选择不会重定向这些读取。
- 收尾自动 Home 从 run 闭包继续传递原 `RunSource`，不依赖已清理的活动指针；后台回位与自动标定读取保留原地址。声明式 Home 每臂复核原端口的 `runtime_id` 和已声明的 `binding_digest`，身份/绑定变化后不下发剩余动作，已完成部分如实保留。显式单机 Home 的连接与 profile 也在受理时深拷贝；没有 Home 声明时不构造全零关节目标、默认夹爪值或 reset。此项仍需分别核验仿真与物理端，不代表原生 Run/VLA 已通过。
- 受理的同一 `RunSource` 继续传给 launcher、跟随和人工遥操；配对只探测显式输入端，不重查下一执行目标。VLA 坐标映射只消费画像中显式的 `vla_rap_pose_frame`，不从两台机器当前姿态推导标定；观察任务清除继承的模型变换。当前没有新增公开标定保存接口，世界坐标策略仍须先由实际标定配置提供映射。
- RAP V3 模型与遥操命令身份保存私有运行来源。每次打开动作流前读取真实 Describe，比较受理 runtime_id 和能力绑定；原生 Write 保留受理 binding_digest，由 Runtime 校验 Describe→Write 间的绑定变化。流内使用独立描述副本，其他读取不能替换转换依据。停止/取消仍可使用原控制通道。该机制不增加 RPC，不声称原协议提供不存在的原子 runtime_id 比较字段。
- 空闲读取使用 `SelectedReadSource`：从已发现注册表一次冻结原生选择的地址、画像和媒体入口；不创建任务，不为每次状态轮询另开 Describe。活动 `RunSource` 优先，其次 native 选择，最后才是 legacy 主从配置。非法或离线 native 选择保持标识并清空读地址/相机，不回退 Desktop。缓存标记包含选择 revision 和已发现的 runtime/bindings，仅用于应用缓存，不是设备 epoch；任务受理仍独立 fresh resolve。
- 主窗口实际挂载 `NativeContextBar.vue`，在线注册机不按 master/slave 禁选；当前执行和下一任务选择分开显示。选择仅写原生 context/select 或 clear，携带 expected_revision，不改主从、不激活或发车。冲突只读重同步，不自动重试写入；旧轮询不能覆盖较新选择。切换空闲目标及任务开始/结束时刷新实际读画像，控制栏和媒体消费同一执行上下文。
- 新鲜度在 Store 选择候选时应用已有 source 年龄预算；可等待同一请求内的真实新样本，陈旧样本不先记为 consumed。持续陈旧仍有界拒绝，保留原时间戳/时钟和 prefer_source 最新时钟语义，不通过重贴时间或放宽预算恢复。显式 inspection 历史读取保持独立。
- 临时跨目标拒绝门 `native_routing_not_ready` 已由实际路由和命令 pin 替代。本地回归不代表原生仿真/物理设备或 VLA 端到端通过；回位标定写回归属、环境管理写入 pin 及完整现场验收仍需继续。
- `NativeReadonlyPanel.vue` 可读明确标记的检查快照，按各机 schema 原样显示并保留采样时间；这是单机详情入口，不是全局 native 状态/媒体上下文。
- 证据测试：`test_native_context.py`、`test_native_operation_pin.py`、`test_independent_recording.py`、`test_run_source_launch_config.py`、`test_run_source_write_pin.py`。后者使用真实 loopback RAP/command IPC 检验正常写入与换源拒绝，运行对象为合成服务；真实 UR 原生动作/Stop 的历史验证不替代本次 Run/VLA 验收。

## 9. 回归与真实 E2E 验收

单测（不依赖 fixture 当验收）：

- `test_registered_targets.py`：400/404/503、递归只读/深隔离、无需 Home、`source_epoch is None`、不导入 server/runtime。
- `test_native_context.py`：旧 JSON round-trip、mode=native/legacy 互切、DELETE 回 legacy、revision CAS、坏 ID fail closed、master/slave 字节不变、选择路径零 motion 调用。
- `test_native_pin.py`：Run/录制期间可切下一任务但当前 pin 不变；旧 global 调用点清单化；真实 start/write 才走既有 owner 409。
- `test_native_observation.py`：0/1/3 相机清旧、真实 RGB Read 无 WHEP 仍出快照、unknown 为空/unsupported、无 target_groups/14D 假设。
- `test_native_vla_gate.py`：无兼容声明禁 Run/VLA；SDK 额外 limits 仍 delegate。

只读 E2E（真实 endpoint；fixture 通过不算验收）：

1. 对 Desktop/G/Robo/第四台分别 `Describe`，解析 `runtime_id`、dev/cap 实际数与相机数（0/1/3），只读不 action。
2. 选择→GET context→只读 RGB Read/录制目标解析，确认 pin 固定、旧图被清、无 WHEP 时仍显示真实快照。
3. recording-only 下切换下一任务，确认当前录制 pin 不变、显示“当前录制固定目标”、无 Stop；Run/teleop active 时只允许浏览和预选，不改当前 pin。
4. G1 仅在统一 final publish 后登记再跑；此前只作设计实例。

## 10. 未决点

- 录制作者所在树的 pin 消费版本号与字段冻结需双方确认。
- `provider_fingerprint` 仅 provider-owned 行可用；普通用户注册行保持缺省。
- legacy 模式默认清空 native `selected_machine_id`；是否保留“上次选择”只作 UI 记忆，不参与解析，待确认。
- context revision 为服务端全局；多标签页以 CAS 失败提示重载，不做 per-client 分叉。
- 无 pin 调用点的迁移顺序待 P1 评审；未迁移前不得宣称“Run 跟随新全局选择”。

## 11. 原始 `feat/complete-robotics-source` 参照范围

- 本地**没有** `refs/heads/feat/complete-robotics-source`；本地仓库存在远端跟踪 `refs/remotes/origin/feat/complete-robotics-source`（`d1fe20889e47f2fa117ab87a21b29c88174c431a`，merge-base `752418409ced28ff162ea6ea7eafaa64cb9303d3`）。
- 本阶段**未做代码对比、未验证内容**，只取相关路径名单作后续有界对比：`rap_runtime/machine/robodojo/*`（adapter/engine/transport/recording/capture）、`rap_runtime/machine/x2real/*`（adapter/binding/camera_geometry/transport/preview）、`machine/registry.py`、`platform/run_admission|run_launch|execution`、`system0_registry|system0|rap_discovery|platform_recording|recordings`、`observations/service`、`web` 的 CameraWall/RobotStateCard/RunForm/System0Panel。
- 后续逐项归位：provider/adapters、状态/相机、任务卡片、录制、动作契约分别判定“插件私有”还是“平台公共能力”，禁止整分支盲合。当前优先全局 native 接线，H 按用户要求保持关闭；本分支只作有界参照。
