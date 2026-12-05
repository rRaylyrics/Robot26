# RAP v3：设备能力上的 Describe / Write / Read

本实验分支使用硬件节点、能力属性，不将每个能力变成独立节点。
协议入口只有 `rap.v3.RAP` 的三个 RPC：

```protobuf
rpc Describe(DescribeRequest) returns (Description);
rpc Write(stream WriteInput) returns (stream WriteEvent);
rpc Read(ReadRequest) returns (stream DataFrame);
```

Read / Write 是数据与操作入口，Describe 是发现入口。无需额外 Open/Close RPC：
调用 Write 建立本次操作，输入 half-close 表示数据发送完，服务端完成执行及收尾后结束反馈流。
Read(ONCE) 返回一帧；Read(CONTINUOUS) 订阅，客户端取消该 RPC 释放订阅。
Read 取消不会取消一个独立的 Write 操作。

这是破坏性的 wire 升级，旧 rap.v2 的 State / Motion / Env 服务不再注册。
执行器直接使用 WriteInput / WriteEvent / OperationStatus。旧 ActionInput、ActionStatus、ActionEvent 和独立 StatusRequest/Response 已删除。
ControlRequest 等仅作为管理能力的内部结构化数据，不是额外 RPC。
既有调试器、MCP 或其他消费者必须升级到本协议才可连接。

RAP 封装设备或仿真器已有的能力。适配器按各能力声明的完成条件返回，应用依据回执与观测决定任务的下一步。新增能力和限制须遵循[原生能力与 RAP 的职责](adapter-compatibility.md#native-capability-boundary)。

## 寻址与发现

`(instance_id, capability)` 唯一确定能力。例如 `left.move_eef` 是文档简写，
实际发送 `instance_id="left", capability="move_eef"`；设备 ID 内可以有点号，不能按字符串拆树。

Describe 返回完整 devices 树及 capabilities。targets/profile 仅过滤能力，不截断树。
每个能力包含：

| 字段 | 含义 |
|---|---|
| definition.access | read 或 write；决定可调用的 RPC |
| definition.kind | action/state/observation/service/stream 等业务分类，不决定传输方向 |
| definition.input/output | JSON Schema；二进制用 contentEncoding=binary 声明 |
| definition.read_options | Read.options 的 JSON Schema |
| definition.semantics | 单位、时序、编码、上限、完成和取消语义 |
| contract | 公共契约的版本 URI 与正文摘要；独立于设备实例 |
| binding_digest | 服务端计算的实例身份、有效定义、依赖、资源与实现绑定指纹 |
| dependencies / dependencies_complete | 本 Runtime 内依赖与完整性标记；不自动编排 |
| dependencies[].expected_identity / expected_contract | 可选的依赖来源身份与精确契约要求；注册前核对 |
| binding.dependencies / binding.resources | 服务端按拓扑解析的依赖身份/契约/绑定 pin 和完整资源声明，参与 binding_digest |
| resources | 本地 ControlResource key；对应稳定资源身份与仲裁者，不必是硬件节点 |

同一设备可以有读和写能力，例如 microphone.audio(read)、speaker.audio(write)、
left.state(read)、left.move_joints(write)。双向设备可分别声明 capture/playback。
结构关节没有处理器就没有可调用能力。

robot(type=robot) 与 environment(type=environment) 是同级根节点，parent_id 为空；其余非空父节点必须存在且无环。对外没有 runtime 节点。
只有后端实现了可选功能才声明对应能力；未知能力返回 NOT_FOUND。

## Write：结构化请求与二进制流

每个 WriteInput 有 request_id、从 1 连续递增的 sequence、input_timeout_ms、非空 targets。
每个 WriteTarget 指定设备、能力，并显式设置以下之一：

- values：结构化对象，按能力 input schema 校验；空对象也需显式设置。
- data：原始二进制 bytes，同时提供声明的 encoding；按能力块大小上限检查。

expected_binding_digest 可选；不匹配时在执行前拒绝。timestamp_unix_ns/clock_id/timestamp_source
供提供方消费输入源时间信息；通用路由不将它们解释成预约执行时间，也不承诺音视频同步。
同一流内 request_id、超时、目标顺序、设备/能力、契约 pin、encoding 不得变化。
当前只允许原生机械臂执行器的多个目标组成一个同步批次；任意外设的跨能力原子批次没有实现。

Write 返回 WriteEvent(type, operation)，操作使用通用 operation_id：

```text
accepted → progress → progress → completed(status=succeeded)
                              ↘ failed / cancelled
```

原生动作沿用已有事件与完成判断。通用流在每批处理完成后发 progress；其 executed_sequence
仅表示提供方已处理该批，物理到位/实际播放须看能力语义及最终结果。
单请求管理能力（reset/control/plan/recording）等待一个输入及 half-close 后才产生副作用，成功返回 completed；
发送第二批则在副作用前拒绝。不能依赖每种能力都发 accepted/progress。
协议校验、输入超时和提供方异常也可能用非 OK gRPC 状态终止，客户端必须处理流错误并按 ID 查询已有记录。

输入等待默认 2000 ms，显式范围 100..60000 ms；首条输入最多等待 5 秒。
输入 half-close 后停止输入超时计时，但仍需等待设备完成与 drain/stop。
原生动作输入排队、批次校验、到位判断、暂停、回合预算与录像沿用原执行器；并未改成任意 topic 发布。
通用流按批 await 提供方处理，不创建无界应用队列；传输背压不等于实时音频缓冲器。

RPC 取消或断流/超时会进入外设 finish，取消 token 在 drain 期间仍是实时的。
资源保持占用、操作保持 running，直到实际收尾完成；清理失败记 failed 并隔离相应资源，后续写入拒绝。
提供方必须实现有界的 drain/stop，不可直接把协程取消当成设备已停止。故障外设检查修复后重启服务；
robot.stop 只管理原生执行器，不清除外设故障。

### 重试与结果

实时操作与完整返回值在进程内有界保留。启用 `--operation-journal /private/data/operations.sqlite`（或 `RAP_OPERATION_JOURNAL`）后，原生动作 Write 另外保留最小凭证。配置使用已有私有持久目录，每个 Runtime 使用自己的文件。容器升级须挂载同一个目录并保留 runtime_id。该配置默认关闭，也可在只读实例上打开同一历史库进行查询，但同一个文件只允许一个服务持有。

Describe 返回本次启动的 `boot_id`，`execution.native_write_receipts` 声明是否启用凭证。启用时，原生动作开始前先提交受理记录。完整批次执行后的计数异步写入，至多每秒一次，随后在发送终态前尝试提交最终计数与状态。凭证保存最近 2048 条，保留期间拒绝旧 ID 重放。完整请求、图像、厂商错误文本和返回结果不写入数据库。

重启后可用 Read.operation 按原 ID 查询。没有终态凭证时返回 `status=unknown` 与 `receipt.outcome_unknown=true`，已保存的执行计数只是下界。终态是否已落盘用 `terminal_recorded` 表示，`cleanup_unconfirmed` 保留中断或收尾失败信息。已保存的终态不证明硬件已解除控制。仅凭 `NOT_FOUND` 无法推断未执行，不能自动改 ID 重发。管理操作与独立外设 Write 仍使用原有进程内记录。

| 能力 | 同 request_id 重试 |
|---|---|
| 原生动作 | 保留完整输入比对；已完成且输入一致时复用结果；活动、输入不完整或冲突时拒绝 |
| 单请求管理能力 | 相同请求复用原任务/结果/错误；不同请求拒绝；新 stop 意图需新 request_id |
| 通用连续流 | 拒绝重放，返回 ALREADY_EXISTS；按原 ID 查询结果，不自动重播已消费音频 |

reset 和录像收尾在客户端断开后继续完成，用同一个 ID 查询或重试。
不要在结果未知时换 ID 自动重复有副作用的请求。历史记录淘汰后不保证识别旧 ID。

## Read：采样与订阅

ReadRequest 包含完整 targets、mode(ONCE/CONTINUOUS)、rate_hz、max_age_ms、max_skew_ms 和 options。
空 targets 仅选择原生设备 state，不隐式订阅相机或麦克风。默认连续请求频率为 5 Hz，最大频率由能力声明；
ONCE 忽略 rate_hz。并发 Read 数由部署容量配置，不是固定 16 个客户端；普通数据读取和执行查询有独立额度。可合并的原生快照对同一组 targets/options 共享采样，各订阅者保持独立频率、sequence 与新鲜度检查；连续状态可以合并中间变化，不是可靠事件日志。配置与测试见[公共读取容量](operations/read-capacity.md)。

DataFrame 有订阅序号和 samples；Sample 含 target、源时间戳、时钟域、来源、encoding、values 或 data。
同帧必须覆盖全部目标，时钟可比较，偏差满足 max_skew_ms（0 表示默认 100 ms）。
max_age_ms=0 不限制源数据年龄，正值检查年龄；不允许给旧传感器数据刷新时间戳。
软件管理状态的 timestamp_source=computed，Mock 音频为 simulated。

原生状态/相机可读取同一共享快照。不同提供方的目标不能合并为一个伪同步帧，应分别订阅；
独立音频与机械臂数据之间没有同步保证。取消 Read 会关闭提供方迭代器。

## 业务能力映射

| 原业务接口 | v3 调用 |
|---|---|
| State.Describe | Describe |
| State.Read | Read(设备.state/rgb/depth/…) |
| Motion.ExecuteAction | Write(设备.move_joints/move_eef/…) |
| State.GetStatus | Read(operation={operation_id 或 request_id}) |
| Motion.Control | Write(control={cancel/pause/resume:{operation_id 或 request_id}})；整体停止用 Write(robot.stop, values={reason}) |
| Motion.PlanAction | Write(robot.plan)，values={targets:[{instance_id,capability,values,…}],expected_episode_id} |
| Env.Describe | Read(environment.description) |
| Env.GetState | Read(environment.state)，options={include_score:true} |
| Env.Reset | Write(environment.reset)，values={seed,task,expected_episode_id,options} |
| Env.SetRecording | Write(environment.recording)，values={enabled:true/false} |

Describe.status 返回服务级 healthy / busy / control_error 和能力 availability。可选 `status.health` 分别汇总控制动作、状态、观测及视频预览的 available/degraded/unavailable 数量。没有对应能力的分组为零，控制当前是否空闲仍需看 busy。媒体统计反映描述或探测结果，实际播放需另行验证。targets/profile 只筛选能力与状态明细，所有汇总值仍覆盖整个 Runtime。后端健康探测失败仍返回声明和 unavailable 原因。
Read.operation 必须带非空 request_id 或 operation_id；返回 DataFrame.operation，不含设备 samples。
实时记录及可选原生动作凭证均有界。无记录时返回 NOT_FOUND。CONTINUOUS 只发送变化，并在投递终态或重启后的 unknown 后结束。
持有 Write 的调用方仍直接 call.cancel()；其他客户端使用独立的 Write.control 按 ID cancel/pause/resume。
原生动作和有 finish 的外设流支持按 ID 取消并等待清理；单次 reset/录像收尾不能取消，返回 FAILED_PRECONDITION。
pause/resume 仅适用于声明 pausable 的活动原生动作，外设不支持时返回 UNIMPLEMENTED。
WriteEvent.operation 是此次控制请求的记录，operation.control.operation 是被控制操作的状态；控制请求 ID 必须不同于目标请求 ID。
robot.stop 只停止整个原生机器人执行器，不清除外设故障，也不等同硬件急停。
Describe.status 的原生能力明细由后端探测；管理/外设能力的 available 表示处理器已注册且无已知关闭或资源清理故障，不代表物理健康验收。外设任务纳入 busy，清理失败标记相关写能力 unavailable。

## Python 调用：客户端只有三个方法

```python
description = await client.describe(pb.DescribeRequest())
feedback = client.write()                  # 始终返回双向流
frames = client.read(pb.ReadRequest())      # 始终返回数据流；默认 ONCE
```

客户端仅透传 protobuf 请求和 gRPC 调用选项（timeout/metadata 等），不识别列表是否表示单次或连续操作，
不自动生成 request_id/sequence，不另设 write_once/write_stream/stream_read/describe_devices。
返回的都是原生 gRPC 调用对象，保留其 read/write/done_writing/cancel 方法。

单次写入就是一个 WriteInput，发送完关闭输入；随后照常消费反馈：

```python
request = pb.WriteInput(request_id="one-operation", sequence=1, targets=[
    pb.WriteTarget(instance_id="left", capability="move_joints", values=target_values)
])
call = client.write()
try:
    await call.write(request)
    await call.done_writing()              # 结束输入，等待执行完成
    async for event in call:
        print(event.type, event.operation)
finally:
    call.cancel()
```

连续写入仍使用同一个 call，多次 await call.write(...)，sequence 从 1 连续递增。
同一批 targets 同时包含 left/right，即为双臂同步批次。
也可向同一个 write 方法传入同步或异步请求迭代器：

```python
# 迭代器只有一个元素，耗尽时自动结束输入；反馈仍然是流。
async for event in client.write(iter([request])):
    print(event.operation)

# 多条 WriteInput 使用相同接口，不需要 write_stream。
async for event in client.write(request_iterator):
    print(event.operation)
```

Read 始终返回流，mode 只决定服务端发送一帧还是持续采样：

```python
targets = [pb.TargetRef(instance_id="left", capability="state")]

# 单次也是异步迭代，只产生一帧后结束。
async for frame in client.read(pb.ReadRequest(targets=targets)):
    print(frame)

# 若只需要取这一帧，可直接使用 gRPC 流的 read()。
frame = await client.read(pb.ReadRequest(targets=targets)).read()

# 连续读取只改变请求参数，不改变方法或返回类型。
frames = client.read(pb.ReadRequest(mode=pb.CONTINUOUS, targets=targets, rate_hz=10))
try:
    async for frame in frames:
        print(frame)
finally:
    frames.cancel()
```

完整双臂例子见 [dual_arm_demo.py](../rap/adapters/robodojo/tools/dual_arm_demo.py)。

## 服务端注册与资源

`io.py` 负责通用路由、schema/pin、流生命周期、操作记录和外设资源；
`management.py` 注册管理能力，`runtime.py` 直接消费 WriteInput，并产出 WriteEvent；不再转换成旧动作消息。
输入 schema/pin 与读取时效只在 io.py 校验一次；后端只处理机型语义。输出 schema 作为契约声明，不逐批重复校验后端自己的结果。
状态统一按 Read 的频率读取快照，无额外 notifier/monitor；reset 去重与任务生命周期只保留 Write 层的一份。
提供方注册 devices 与 Binding(capability, read=…, write=…, finish=…)；
read 为异步生成器，write 按批返回结果对象，finish 等待实际 drain/stop。
有资源的流式写能力必须提供 finish。声明在启动时校验并快照化，不支持热注册。

同一批次显式资源重叠直接拒绝；不同外设 Write 按资源独占直到收尾。
原生 RoboDojo 共享仿真 worker，仍然全局串行，并保守占用其全部原生设备；
独立注册的麦克风/扬声器可以与动作并行。管理能力通过原有执行器锁操作，control 不占写锁以便停止活动动作。
不提供跨进程/跨 Runtime 仲裁，也不保证跨提供方的事务、时钟同步或硬实时。

## 最小客户端与取消

```python
call = client.write()                # 原生 gRPC 双向调用
await call.write(pb.WriteInput(...))
event = await call.read()             # WriteEvent，内含 OperationStatus
call.cancel()                        # 请求停止整个操作
```

单次与连续操作共享同一方法、消息格式和返回类型。输入迭代器耗尽或 done_writing() 表示输入结束；
客户端提前退出消费时，在 finally 中 cancel 该调用。客户端不隐式等待或丢弃反馈。

取消原调用后，通过 Read(operation={request_id}) 确认收尾后的终态；
Read(CONTINUOUS) 在操作终态后自动结束。取消确认属于业务流程，不使用重发动作或自动恢复。
正常结束输入使用 done_writing()，其含义是执行完已接收数据，不是停止。
完整可运行双臂示例见 [dual_arm_demo.py](../rap/adapters/robodojo/tools/dual_arm_demo.py)。

## 协议层执行管理字段

仍只有 Describe / Write / Read 三个 RPC。执行管理不是设备能力，不参与设备契约绑定或占用设备资源。
Describe.execution.query/control 声明新字段支持；客户端必须先检查，旧 v3 服务会忽略未知 protobuf 字段。
服务端拒绝混合目标：Read.operation 与 targets/options/max_age_ms/max_skew_ms 互斥；
Write.control 与 targets 互斥，且只允许一条 sequence=1 的消息并先完成 half-close。保留 targets 原有字段号，互斥由入口校验。
控制与其他 Write 共用 request_id 去重和有界记录；相同 ID/输入返回原控制结果，冲突返回 ALREADY_EXISTS。
只读部署拒绝 Write.control，返回 PERMISSION_DENIED。连续执行查询使用独立的 Read 并发额度，默认 5 Hz，上限 20 Hz。

```python
assert (await client.describe()).execution.query
query = client.read(pb.ReadRequest(
    operation=pb.OperationQuery(request_id="move-001"), mode=pb.CONTINUOUS))
async for frame in query:
    print(frame.operation)

# 另一个客户端需要按 ID 取消时使用；原调用持有者仍直接 call.cancel()。
assert (await client.describe()).execution.control
control = client.write(iter([pb.WriteInput(
    request_id="cancel-001", sequence=1,
    control=pb.OperationControl(cancel=pb.OperationQuery(request_id="move-001")))]))
event = await control.read()
print(event.operation.control.operation)
```

旧 robot.operations / robot.control 路由已删除，调用返回 NOT_FOUND，不提供兼容别名。
此次字段及路由迁移需要客户端、RAP 和 Test Tool 同步升级；历史验收报告保留当时协议原文。
