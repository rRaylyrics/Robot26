# 硬件节点与公共能力模型

对外仍为 Describe / Write / Read。设备是节点，能力是设备属性；不增加 Open RPC。

## 身份与契约

- `Device.identity={scope,local_id}` 是来源身份；`instance_id` 是本次服务的调用路由。
  未显式指定 identity 的内建设备使用持久配置的 runtime_id 作为 scope。
  挂载独立设备时必须保留它的原始 identity；不能用新挂载路径重新生成。
- `CapabilityInstance.contract={uri,digest}` 指向 Describe.contracts 中的共享正文。
- `parameters` 只替换契约模板明确标记的 `$parameter` 叶子，必须满足 parameters_schema。
  展开的有效 definition 仍用于请求校验和 Test Tool 表单。相同 URI 不允许对应不同正文。
- `binding_digest` 取代含义混乱的 contract_id：计算有效定义、契约、实例参数、依赖、资源及实现版本。
  dev13 的原生读取绑定明确记录实际 state 适配器类型，不把共用的 Runtime 路由器当作实现者；
  同一契约由不同后端实现时仍能区分绑定。多目标读取继续共用原 handler，不拆成多个采集。
  `WriteTarget.expected_binding_digest` 固定具体绑定；`expected_contract` 固定共享契约。
  两者可独立使用；不匹配均在 accepted 和驱动调用之前拒绝。
- dev14 在注册时按依赖拓扑生成 `binding.dependencies`（目标稳定身份、契约 pin、目标绑定 pin）
  和 `binding.resources`（实际资源 identity/key/authority/sharing）。这些字段由服务端解析，覆盖适配器自填快照。
  摘要同时包含能力自身 identity；资源别名不变但换了真实资源/仲裁者，或间接依赖换了实现，
  都会改变上层绑定并使旧证据失效。兄弟分支不受无关变更影响。
  `CapabilityDependency.expected_identity/expected_contract` 可固定依赖要求，注册时不匹配即拒绝。
  仍只解析本服务已注册能力，不递归调用 Read/Write，不自动编排或实现远程仲裁。
- 这是 v3 实验分支的字段重命名。客户端和 Test Tool 必须随包更新，并重新 Describe；没有增加旧字段别名。

RoboDojo 的左右臂使用同一 move-joints / move-eef 契约，关节数、TCP 标定和目标 frame
是实例参数。原生执行时间、单位、完成判定和取消边界保留在契约正文，不能作为自由参数掩盖语义差异。
现有 vendor URI 仍是草案，不能因为具备 URI 或抽象类就宣称已成为公共标准、已通过一致性验收。

## 应用按需匹配与替换

应用对每个功能分别声明以下需求，随功能启用更详细地解析 Describe：

| 层次 | 应用读取和检查的事实 |
|---|---|
| 发现 | 设备类型、可读/可写能力、所需视角/侧别、拓扑或显式实例 |
| 匹配 | 支持的公共 contract URI/digest 或有明确转换的版本、必用字段及其 schema；按路径检查单位、frame、采样、同步、完成或失败约束 |
| 绑定 | 实时可用性、实际路由、来源身份与当前 Binding；Write 携带选定的契约和绑定 pin，按运行时准入规则验证完整输入与批次 |

未用于当前功能的扩展字段、可选能力和厂商内部参数可以共存。两台设备满足当前功能的全部要求，
即可在该功能下互换。启用额外功能时再匹配其需求。有明确允许忽略的新增输出可以直接略过；
所选契约的必填输入、约束和传播给应用的失败语义仍须遵守。应用评审过的版本或适配器可以建立
跨契约等价；没有已知语义映射的两个同名字段无法建立等价。

例如，X2Real 仿真与对应真机若都按同一已支持的契约提供某条臂的位姿，并满足应用要求的参考系、
单位和新鲜度，位姿展示可复用同一逻辑。打开仿真场景切换时再查 `environment` 的管理能力。
若另一个应用要读编码器、重放接触过程或控制抓取，它还要核对关节顺序、时钟、工具点及执行完成
语义；同一外观、能力键或机型名无法保证这些要求。读写请求各自绑定到当前选定实例的真实地址、
身份和 Binding。目标变更先重新 Describe 与匹配，旧任务不能使用新实例的 pin 继续执行。

需要复用或新增公共定义时走[能力缺口与公共升位](onboarding/capability-governance.md#4-厂商扩展--公共升位)。

### 夹爪与模型的双向适配

设备需分别声明动作和反馈的单位、范围、闭合/张开方向，以及原生关节到开度的映射来源。
数值 schema 的允许区间不一定等于物理开合端点：例如负数容差不能作为“完全闭合”。
当前 Desktop State 明确声明 `gripper_unit=rad`、`gripper_range=[0,4]` 和
`opening; 0=closed, maximum=open`；G 仿真动作/反馈使用归一化开度，0 闭合、1 张开，
原生 0/1.89 的转换属于设备适配器。这些是旧原生契约，不能把原 URI 的 rad 静默改成归一化。

新接入优先使用 **opening 约定：读写都是 [0,1]，0 闭合、1 张开**。归一化表示有来源的
开合行程坐标，不等于米制双指间距、力、接触或抓取成功；非线性连杆由后端标定映射。
`rap.adapters.common.opening` 提供组合机制，后端提供实际反馈/命令端点与来源。
RoboDojo 加载到行程标定时自动发布版本化的 `.../opening/v1` vendor 契约。Desktop 可用
`--normalized-gripper` 启用同一机制。需要旧 RoboDojo 原生命令接口的客户端可用
`--no-normalized-gripper` 启动服务，切换后重新 Describe 并固定新 binding。当前是已实现的
vendor/draft 接口，不宣称已经完成跨组织的公共 active 升位。X2Real official 的现有
开度契约继续按其声明使用，不通过此开关重复归一化；其他后端缺标定时拒绝开关。

输入越界在驱动前拒绝，整批先换算/验证。RTC 的行与 anchor 同步换算；省略或允许的 null
保持原生保留策略，不改 owner、时钟、取消或完成判定。反馈在物理端点外的传感器值保留在
`opening_feedback.native_value/unbounded_fraction/limited`，标准开度限在 [0,1]，不会拿过冲
扩大物理端点。执行结果中的 `native_feedback` 明确保留原生证据；标准实测开度读取 state。

RoboDojo 旧命令 0.5 并不对应反馈 0.5。新接口以实际关节限位和原生 drive 的关系换算正开度，
恰好闭合时保留原生预压目标；预压不作为额外物理行程，不能用命令值冒充实测开度。
Desktop 的 `gripper_model`/`gripper_model_source` 来自安装或资产配置，未知明确写 unknown；
已知 G/H 可供模型适配器选择对应服务参数，不能从 4、1.526 或 5.5 等数值范围反推型号。

平台还须知道模型源机型的夹爪约定，先转换成开度，再按目标设备的 RAP 声明转换；
模型输入的反馈须做相反方向转换。源约定可以由明确选定的源机型 RAP 声明解析并固定，
不能从目标设备反推训练机型，也不能拿 normalizer 的统计极值当物理端点。
尤其 6D 旋转的训练张量与 Euler 响应维数不同，必须按字段映射索引，不能把旋转统计当夹爪标定。
夹住物体时反馈未到零可能是正常接触；判断抓取还需要实际状态/力反馈和任务证据。

仿真场景目录来自 `environment.description`。只有同时声明环境状态、重置能力及可切换模式时，
应用才开放切换入口；操作绑定当前执行从端，不能因平台设置锚点属于另一台设备而丢失目录或切错设备。

## 结构、空间与资源

`parent_id` 只保留为展示树；Describe 同时返回 `part_of/member_of/mounted_on` 类型化关系。
`frames/transforms` 独立声明空间关系，动态来源指向能力稳定身份及数据字段。
每个可用基座、世界、原生 EE、抓取 TCP 应提供明确 frame 与真实变换；不要求缺少标定的
硬件虚构世界坐标。不同坐标可共存，由应用解析已声明路径，并按同次采样/episode 冻结。
RoboDojo 新 worker 提供加载 articulation 的 `T_world_base`，以及同次采集的
`spatial_reference.{reference_frame,body_frame,T_reference_body,T_eef_tcp,source}`。
`robot_base` 明确是双独立臂根位置中点、第一臂根坐标轴的 **虚拟装配参考系**，
不是 Quanta 底盘或训练集标定；真实左右臂基座另声明为 `arm1.base/arm2.base`。
模型适配器仍需检查共享本体、EE/TCP 约定与模型训练坐标是否相容，几何可转换不证明策略质量。
RoboDojo 的腕部相机属于 cam 组并安装在对应机械臂，前相机固定在 environment_world，
不虚构 head 硬件。动态 world→eef 来自同次采集的 state.T_world_eef；eef→tcp 和 tcp→optical
来自资产标定。使用变换的客户端仍必须按图像采集时间和 capture_id 对齐，不能拼接不同时刻的矩阵。

资源是具有 identity/authority 的独立声明，可注册不对应任何硬件节点的资源，如 motor-bus。
现有本地仲裁只支持 exclusive；RoboDojo 原生执行器还保守占用全部原生资源，保持单 worker 串行语义。
声明 authority 本身不提供跨服务互斥。跨进程 lease/故障隔离仍需实际仲裁实现和测试。

## 实现与媒体

`capability.py` 提供 Capability / ReadCapability / WriteCapability 抽象类。
NativeMotion 使用原来的 Runtime 双臂批次执行器，不把双臂拆成两个并发协程。
WriteCapability.finish 接收实时取消 token，必须等实际收尾；失败会锁定资源。
取消原 Write 后查询 robot.operations 确认终态，取消的 gRPC 流无法保证交付最终反馈。

启用 RoboDojo 预览后，`cam.rgb_stream` 一次返回三路地址；Test Tool 显示可点击链接。
预览是独立视频流，不保证帧同步。`cam.rgb` 继续读取一次原生快照的三路无损图像。
未配置预览时不注册视频能力。MockAudio 已通过抽象能力接入，仍只生成/消费合成 PCM，
不能冒充麦克风或扬声器硬件验收。
