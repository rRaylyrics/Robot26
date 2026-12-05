# 新机型、环境或后端的实现与验收

先按 [已有实例部署的目录发现流程](deploy-existing.md#1-从当前源码选择适配器)检查当前 checkout。已有实现覆盖目标原生接口时，部署新实例即可。本指南用于需要实现新的原生布局、SDK、环境或动作语义的工作。Agent 入口见 [RAP 部署技能](../../SKILL.md)。

开发和验收遵循 [RAP 适配器通用开发规范](../adapter-compatibility.md)。

## 发现实际接口

从当前原生环境确认设备/关节/工具/相机、已加载资产和控制/观测通道。记录身份、SDK/source revision、依赖、单位/frame、命令与反馈的区别、采样时钟、停止/取消及完成语义。缺硬件、模型或标定就明确缺项，不根据相似机型补零、猜限位或默认 home。

先查 [能力参考](../capabilities.md)和已有契约。共同语义相同且只是数值差异时用 parameters/Binding；量纲、坐标、时序或完成行为不同则保留 vendor 契约。`*` 是原生条件具备时的推荐实现，不要求所有机器人凑齐。

扩展已有适配器时，从所选目录的 README 进入机型发现、注册和原生协议文档。依据当前 SDK 接口、注册表和实际原生资产确认可复用范围。同名机型仍需核对原生接口。

## 实现归属与声明

代码、配置、工具、当前文档及测试归所属 `rap/adapters/<backend>/`；只有需要真实边界时才增目录，具体维护见 [目录规范](../documentation.md)。

- 随实现补充或更新适配器根目录的 `README.md`。开头写明设备类别、适用的原生后端和部署入口。详细安装、版本来源、启动参数、验证方法及机型清单或注册表入口归适配器。通用部署页从目录发现该入口。
- 后端管理 SDK/ROS/native transport、owner、生命周期、资源和停止/清理；公共 Runtime 保留现有三 RPC 与批次/operation 机制。
- 对普通能力，使用 `rap/io.py:Binding` 的 read/write/finish 接缝；对已有同步动作执行器才使用 motion 路径。先实现处理器及清理，再声明能力。
- 设备命名、arm/camera 分组和 side/class 属性用 [设备形态](../device-forms.md) 的公共构造器；主从属于应用，不写进硬件 ID。
- 声明本次真实 input/output、单位/frame、资源/依赖、原生来源、URI/digest 和实例参数。无 handler 不注册；已实现但源暂不可用的能力标 pending/unavailable，不能用 Mock 支撑真机声明。
- 不复制或修改共享上游；必要扩展/overlay 在本后端维护固定来源和明确入口。原生线程/进程模型各自遵守，不能照搬别的引擎的调度假设。

对公共 policy 的适配需要当前 native_signature、task/native/TCP 与夹爪映射；见 [可移植 policy](../portable-policy.md)。关节零值、原生 home、环境初始姿态、reset 是不同操作，未知转换不降级为猜测。

## 按语义验证

| 范围 | 验证要点 |
|---|---|
| 声明与转换 | 真实输入到声明的设备/关节/单位/frame 对账，正例及缺项/非法值拒绝；不只做 roundtrip |
| Read | 采样身份/时钟/epoch、age/skew、缺帧和取消；缓存不重标，RGB 与媒体地址分别验证 |
| Write | 全批校验后才产生原生效果，原 ID 幂等/查询、部分与未知结果、取消和 finish/stop 失败 |
| 生命周期 | owner 线程、资源释放、重置/场景代际和独立输出；失败不自动重放未知结果 |
| 媒体/仿真 | 按任务读 [共享媒体](../recipes/shared-whep-media.md)、[执行证据](../reference/execution-evidence.md)及后端录像/时钟资料 |

测试、替身和样本在本后端 tests；公共契约的跨后端比较保留 rap/tests/integration。代码改动完成后运行相关正负例、完整 `python -m pytest -q`、`python tools/check_repository_layout.py` 和 `git diff --check`。

之后在已有授权范围内核验真实 Describe/Read，再按实际目标验证写入、到位、媒体或录制。建立新原生仿真实例可能消耗 GPU、初始化或推进场景；不能当成无侵入连接。公共 active 升位按 [治理](capability-governance.md)，不把发布审核或某次成本实验的 formal gate 当成日常实现许可门。

## 交付

给出原生事实、实现/配置位置、源码 SHA、SDK/资产/标定、contract/binding digest、实际结果和未测范围。区分实现存在、当前注册、只读通过、实际应用、到位和任务成功；Mock/假 SDK 只证明离线行为。需要上级平台适配的接口变化同批验证，保留失败、日志和回退信息。
