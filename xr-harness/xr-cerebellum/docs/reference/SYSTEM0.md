# 独立 System1 与 System0

System1 保留 main 的 `domains/`、`routes/`、`launch/`、Monitor 和 Watcher 结构。
System0 的发现、选择、能力检查及路由集中在 `platform/domains/system0.py`。

- RAP V3 设备线上仅用 `rap.v3.RAP.Describe / Write / Read`；能力、状态、输入事件和媒体地址都来自实际声明。
- 平台内部 `motion_pb2` 只是兼容数据模型/IPC，不要求 V3 设备额外实现旧 Motion/State/Env RPC。
- 旧 `CerebellumMotion` / `Adapter` 只属于显式 legacy 部署，不是新机型接入规范。
- 视频：浏览器使用所选从端声明的 WHEP 地址；没有 WHEP 时使用该从端共享图像缓存，并显示真实降级状态。
- 运行期间禁止切换；观测缓存按后端区分，录制收尾和后台归零绑定原后端。

System1 不需要 ROS、厂商 SDK、Docker socket 或设备挂载。已有 System0 服务无需再次启动。

平台和 Client 不得直接导入厂商 SDK、操作机器人 ROS topic、SSH 执行机器人命令或读写机器人文件。
私有协议与 SDK 的转换由机器人侧 Adapter 承担。平台先按 RAP 声明投影或组合已有能力；
没有足够事实完成转换时明确报告缺口，不按主从角色把硬件能力置灰。
V3 的 `rpc_service` 为 `rap.v3.RAP`，不能因为设备没有旧 Motion 接口而拒绝它。

## 当前执行来源与兼容设置锚点

主端只供遥操，从端决定状态、视觉、模型、动作、停止、录制和默认回位来源。
没有主端时仍可运行模型；显式取消从端时不回退到另一台机器。
已开始的任务、录制和显式 machine operation 保留其冻结对象，不能随随后选择漂移。

`GET /system0` 的 `execution` / `execution_profile` 是实际执行身份与能力。
`selected` / `selected_profile` 保留旧设置锚点；两者可以不同，消费者不能用设置锚点寻址设备。
默认 motion 地址、observation key、媒体和能力查询共用 `execution_id` 规则。
`POST /system0/refresh {}` 只重新描述当前从端；指定 `system0` 可刷新一台明确连接，不改变主从选择。
`GET /state` 的 robot 保留源时间戳、原始 world 状态与可选同源 policy 状态；
不会用接收时间伪装刷新。模型坐标与夹爪见[明确的 policy frame](VLA_POLICY_FRAMES.md)。

移除连接要求先取消该设备的主从选择，并在任务空闲时操作。部署清单提供的连接也可移除：
平台在用户连接文件持久保存 `removed_provider_ids`，保留清单原件，重启不会自动加回来。
明确重新添加后成为用户连接，旧 provider 选中标记不会继承；详见
[设备插件与恢复方式](../../cerebellum/plugins/device_providers/README.md)。
`media_declared` 包含逐相机声明的 WHEP/MJPEG 地址，不要求所有机型提供统一媒体 base；
它只表示声明存在，是否可播放仍须实际验证。

原生单臂设备可以按其已声明的臂状态与动作契约选为从端；这不会给它补出第二只臂，
也不会赋予双臂模型契约。设备功能列表按真实状态、夹爪、回位及环境重置声明显示，
遥操配对与模型匹配分别校验所需臂、单位和相机槽位。
双臂 VLA 投影要求两臂完整轨迹/状态契约及 front/left/right 三个不同槽位；
三路相机数量本身不能证明兼容 14 维模型。原始 RAP 声明、单位及 ID 始终保留。

## 启动

从仓库根目录按 [XR Harness 部署指南](../../../DEPLOY.md) 安装小脑平台。在站点文件中设置
`rap.id`、`rap.address` 和 `platform.port`，或在 WebUI 的 System 0 页面添加已运行的 RAP。
安装后运行 `./xr-harness doctor --config <站点文件>`，确认设备的 Describe 和 Read 正常。

切换真机或仿真只需要连接配置，无需重新构建平台。缺失高层能力时，应用端可组合已声明的底层能力补齐；必要的控制能力、目标或标定不足时才报告缺口，不能通过硬编码平台名猜测。
`CEREBELLUM_SYSTEM0_LEGACY=1` 仅用于尚未实现 Describe 的旧部署。

完整动作/VLA 验收需要单独配置兼容模型与现场操作条件；只读自检通过不代表这些功能已验收。

## Remote capability standard

See [历史说明已归档；当前开发规范](../development.md) for the versioned Describe extension, legacy RPC compatibility, remote diagnostics and queue ownership.

## 平台功能解耦

接管回放、实测轨迹历史和任务记录由 Client 管理；设备录制由 System0 提供，
Client 通过标准接口下载并合并产物，不依赖机器人 Replay RPC 或共享目录。
协议消息来自安装的 SDK。完整边界与采样语义见
[历史说明已归档；当前开发规范](../development.md)。

## 2026-09-18 职责收敛（未部署）

运动回放由平台订阅 StreamState 维护历史并发送 ExecuteActionChunk；不再提供四个
专用 ReplayControl/ReplayFollow RPC。设备录制统一走 StartRecord/StopRecord，新增
GetRecordArtifacts/DownloadRecordArtifact 合并产物。StreamInputs v2 只传按钮和轴，
业务含义由平台映射。详见 [历史说明已归档；当前开发规范](../development.md)。


## 归位编排与能力引用

平台优先调用设备声明的 `return_home`。执行端只提供关节原语时，平台根据 `move_joints` 的 `joint_home` 声明和同回合的实测参考，使用[通用关节归位实现](../../cerebellum/platform/joint_home.py)。RoboDojo 与启用该声明的原生 X2Real 共用这条路径。顶栏和任务结束归位使用同样的能力选择规则。新 System0 接入时，按[归位公共约定](../../../rap-runtime/docs/adapter-compatibility.md#shared-home)发布能力即可。

平台按声明编排完整目标组：`required_instances` 必须同批提交；显式
`synchronous_targets=true` 与完整 `target_groups` 也可使用一个 Write。没有这些事实时
保留独立操作，不能启动两个竞争全局写资源的线程冒充同步。成员来自引用，可包含手臂、
头或腿，不在应用端写死双臂。每个依赖引用应解析到同一 Description 中真实存在的能力，
同批资源声明不能重复冒充两个写者；整个执行仍由单一 owner 与原生停止保护。

当前 G 的原生关节空间 Home 使用上述同步路径，保留本回合真实初始关节快照和实测到位检查。
Desktop 已部署版本的 Home 是四臂完整组，不能当作四个独立单臂 Home。两者的目标范围
都由各自 Describe 决定，应用角色不改变硬件事实。`duration_s` 的轨迹时长与实际墙钟耗时
分别记录；仿真未实时运行时，不能把 2 秒轨迹直接标成 2 秒内实测到位。


平台“回位”的 G 夹爪结束目标为闭合：仅当原生 Home 输入明确提供 `gripper_position`
且声明 `gripper_position_convention=normalized_opening_0_closed_1_open` 时，平台在同一
Home 目标中发送0。X2Real `return_home/v5` 可在关节回位窗口内驱动对应原生夹爪term，
并联合检查关节与夹爪的实测到位。原生调用省略该参数仍保持开度；不能按 `[0,1]` 数值
范围猜测其他设备的闭合方向。取消时保持实测关节与夹爪位置。
