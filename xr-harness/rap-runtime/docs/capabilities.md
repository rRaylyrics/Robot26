# RAP 能力总表与目录约定

状态：当前接入规范与能力参考；本表不是某台设备已实现能力的证明。实际可用项以该实例的 `Describe`、contract URI/digest、Binding 和原生验证结果为准。

## 总表、公共实现和机型实现

| 位置 | 内容 | 不放什么 |
|---|---|---|
| 本表、[协议](protocol.md)、[公共契约](public-model.md) | 跨机型能力的参考、语义、单位、查找入口和推荐项 | 某台机器的地址、标定、SDK 调用 |
| `rap/data/contracts/`、`rap/data/suites/` | 随包发布的公共契约目录与套件元数据；状态由真实证据决定 | 伪造的 active 状态、运行配置 |
| `rap/contracts.py`、`rap/catalogue.py`、`rap/io.py` | 契约参数化、校验、公共能力路由 | 按机型名称猜参数或改变语义 |
| `rap/media/`、`rap/adapters/common/` | 可复用的 WHEP、设备树、坐标/臂组等机制 | 某个 SDK 的私有行为 |
| `rap/adapters/<backend>/` | 后端自己的声明、原生 driver、生命周期、读写处理器 | 另一个无关机型的实现 |
| `rap/adapters/<backend>/machines/` 或该后端内的独立机型模块 | 同一后端不同模型/环境的发现、映射和真实实现 | 复制整个 Runtime、为新 endpoint 复制 driver |
| `rap/adapters/<backend>/configs/<model-or-family>/` | 所属后端/机型的外部绑定、资产清单和示例 | 私密站点配置、替代真实 driver 的静态数据 |
| 根 `tools/` / 后端 `tools/`、分组 `tests/` | 公共/后端操作、测试替身/样本、原始历史记录；完整职责见 [目录](repository-layout.md) | 混放的后端工具、在线可用性声明 |

“继承声明”指遵守同一公共契约并绑定自己的实现，不要求强制采用 Python 继承。复用 `ContractRef + parameters` 时，保持正文 URI/digest 和可展开的有效 schema 一致；语义不一致就使用自己的 vendor 契约，而不是同名冒充。通用约定不增加 RPC，仍只有 Describe / Write / Read。

## 能力参考与强烈推荐项

`*` 表示：**在相应硬件/环境具备原生支持时，强烈推荐评估并实现**。不是对所有机型的硬性要求，不要求为了凑表安装硬件或宣称不存在的功能。应用先按实体种类、capability、schema、单位、frame 和契约查找，不按机器人名字猜。

| 推荐 | 能力意图 / 常见 capability | 适用条件与共同约定 | 主要实现参考 |
|---|---|---|---|
| * | 实测机械状态 `state` | 有关节/执行器；反馈、单位、顺序、采样时钟和源身份真实，不能用命令值冒充测量值 | `rap/adapters/robodojo/` |
| * | 原生关节目标 `move_joints` / `joint_command` | 原生支持关节位置控制；保留驱动的单位、frame、限位、完成与失效语义 | 各后端自己的 profiles/driver |
| * | 轨迹 `follow_trajectory` | 原生有轨迹执行器；实际周期、插值、加载游标、取消/收尾明确；RTC 能力单列验证 | Desktop、X2Real、RoboDojo |
| * | 相机帧 `rgb` | 有真实相机/渲染源；尺寸、编码、曝光/采样时间、帧身份真实，旧帧不重标时间 | 各机型相机 handler |
| * | 视频预览 `rgb_stream`，优先 WHEP | 已有原生视频直接接入；仅有 RGB 时评估公共 WHEP 桥，保持真实采集源和共享缓存 | [媒体模块](../rap/media/whep.py)、[媒体配置](../rap/media/config.py) |
| * | 相机几何 `camera_geometry` | SDK 或标定提供真实内参、坐标轴、安装/外参来源；缺项不能填单位矩阵冒充 | X2Real、RoboDojo 的 camera_geometry |
| * | 回位 `return_home` / `home` | 存在原生 home 或同回合有来源的参考姿态与完成标准；不能用 reset 代替 | 各机型的原生回位实现 |
| * | 夹爪目标 `set_gripper_position` | 确有电动夹爪；命令端点、测量值、物理开度和 effort 分开，不能按数值大小猜范围 | Desktop、EX002、X2Real |
| 条件项 | 末端目标 `move_eef` / 公共 TCP policy | 原生支持，或绑定了真实模型/标定；米、旋转约定、工具点、参考 frame 与到位证据明确 | [可移植 policy](portable-policy.md) |
| 条件项 | 深度 `depth` | 有实际深度源与编码/单位，不能由 RGB 合成冒充传感器 | 各相机适配器 |
| 条件项 | 示教 `hand_guiding`、原生输入 | 硬件与原生控制模式实际支持；主从角色仍由应用分配 | Desktop |
| 条件项 | 环境描述、状态、评分、reset/场景切换 | 真实仿真/环境 API 支持；episode、终止、评分和 reset 分开，不把真机包装成可加速世界 | X2Real、RoboDojo、RoboVerse |
| 条件项 | 新回合步数预算（环境 reset 参数） | 环境自行声明 `reset_options` schema；`episode_budget` 指明单位、参数和状态字段。原生动作控制步、物理步与应用模型 cycle 分开；覆盖仅对新 episode 生效，不更改成功/失败条件 | RoboDojo `environment.description` / `environment.reset` |
| 条件项 | 仿真时钟、同步录像帧 | 原生曝光/物理步、实测状态与已应用动作有可证明的对齐来源；缺帧显式报告 | [RoboDojo](../rap/adapters/robodojo/README.zh.md) |
| 条件项 | 音频、底盘、腰/升降等 | 按设备事实单独声明，能力名称和资源来自真实 handler | 对应后端；Mock 只证明合成数据 |

协议取消和资源释放属于 Runtime/Binding 的执行契约，不能仅靠新增一个名为 stop 的空能力来宣称可停机。共同语义一致的能力才复用公共正文；同名 capability 的 vendor URI 不自动等价。公共目录的 draft/active 与具体设备是否可用是两回事，见[契约治理](onboarding/capability-governance.md)。

## 注册时逐项判断并补齐

自动注册技能入口：[SKILL.md](../SKILL.md)。Agent 为当前机型维护一张对照表：能力、原生依据、实现位置、公共复用点、缺项/成本、实际验证结果、最终声明状态。

1. 先发现真实设备、SDK、单位、时钟、媒体和生命周期，再查本表及现有契约。
2. 对 `*` 项逐一判断。如果已有真实源、公共模块可直接复用且在本次授权范围内，直接在该机型目录完成接入和测试，不只留下建议。
3. 需要新硬件、未知标定、额外 SDK 或不明原生接口的，记录缺项；不要空实现、复制相似机型或自动扩大工作范围。
4. 先实现真实 handler，再生成/注册 Binding。缺失能力不注册；依赖暂不可用的已实现能力按真实 unavailable/pending 反馈，不能用 Mock 支撑真机声明。
5. 验证声明、只读数据、失效与取消；运动和 reset 按已有实际授权验收。把“代码已实现”“已注册”“只读通过”“运动通过”分别记录。

### WHEP 的推荐补齐路径

先找原生 WHEP；已有时直接公开真实 endpoint。若没有视频服务但 SDK 能稳定提供真实 RGB，可复用 `rap.media.WhepBridge`与已有 MediaMTX/FFmpeg 配置。具体相机枚举、读取、源帧身份、时间戳和生命周期仍由该机型实现提供；共享编码桥不应再创建第二套原生采集。

必须实际验证信令、UDP、浏览器接收 track、连续解码出帧、画面新鲜度以及重连/停止。只有 URL 或 ready 标签不算通过；缺媒体依赖时先记录未实现/不可用，不能伪造地址。不能把兼容 RAP 图片读取称作已经提供 WHEP。
