# 硬件节点上的能力声明：实验版本

声明设计基于 `dev_alan_robodojo_rap` 的 `1800df5`。现已接入 RAP v3 的
Describe / Write / Read；仍使用设备树与 `(instance_id, capability)` 寻址。
没有能力节点、端口、Open 或 Exchange；执行器保持原业务语义。详见 [当前协议](protocol.md)。

## 声明长什么样

`RAP.Describe` 仍返回完整 `devices` 和按设备归属的 `capabilities`。
纯数据函数 `device_view(await client.describe())` 将同一份结果组织成设备属性，便于展示；客户端不增加发现方法：

```python
{
    "instance_id": "left",
    "type": "arm",
    "parent_id": "robot",
    "capabilities": {
        "move_eef": {
            "definition": {
                "profile": "rap://robodojo/move-eef/v3",
                "kind": "action",
                "access": "write",
                "input": {...},       # target_pose / mode / completion 等 schema
                "output": {...},      # 实测误差、完成条件、录像等 schema
                "semantics": {...},   # 米、world、抓取 TCP、时序和取消行为
            },
            "binding_digest": "sha256:...",  # Runtime 计算，客户端原样传回
            "dependencies": [{
                "target": {"instance_id": "left", "capability": "state"},
                "reason": "规划、计时及完成判定需要实测状态",
            }],
            "dependencies_complete": False,
            "resources": ["left", "left.gripper"],
        },
        "state": {"definition": {...}, "binding_digest": "sha256:..."},
    },
}
```

上面是省略 schema 的示意；protobuf JSON 默认省略 false 和空列表。
可直接查看 [RoboDojo 假驱动声明样例](../rap/adapters/robodojo/docs/capability-declarations.example.json)：
包含 硬件及明确的软件实体、注册能力的声明摘要，不代表实机或 GPU 验收。
`device_view` 只是客户端投影，不维护第二份注册表，沿用 devices/capabilities 的归属结构。
父子关系仍由 `Device.parent_id` 声明，不能从点号推断设备组成。

## 三个声明的含义和边界

### 契约

公共 `contract={uri,digest}` 固定共享契约正文；用声明允许的 parameters 展开为
`CapabilityDefinition`：profile、kind、access、input、output、read_options、semantics。
`binding_digest` 是实例身份、有效定义、契约、参数、解析后的依赖与资源及实现版本的指纹，规范化 JSON 后用 SHA-256 计算。
依赖/资源的列表排列不影响指纹，字段语义、绑定和完整性变化会改变它。
verification 与动态媒体地址不参与指纹。

binding_digest 固定具体实例绑定；跨设备共享的类型身份由 contract 表达，二者都不是数字签名或物理等价证明。
schema 中的实例参数已经参与哈希；不同实例不承诺具有相同哈希。
客户端视为不透明字符串，不跨语言重算。未描述的驱动行为变化无法由哈希检测。

`Write` 的每个 WriteTarget，以及 robot.plan 输入中的目标 可选携带 `expected_binding_digest`。
WriteTarget 还可用 expected_contract 单独固定公共契约。
不匹配返回 `FAILED_PRECONDITION`，发生在 backend validate/plan/execute 前。
同一动作流的 pin 不得变化，请求 ID 重试也必须保持 pin；变更 pin 不会重新执行旧请求。
v3 客户端可省略 pin；旧 v2 RPC 客户端需要升级。Read 的契约 pin 不在本轮范围内。

Runtime 对注册声明做独立副本；需要更新声明时重建 Runtime，没有热注册。

### 依赖

使用精确的 `TargetRef(instance_id, capability)` 加 reason，表示实现需要的能力/数据，
不是指示 Runtime 先调用一遍依赖 RPC。动作需要状态，但执行器仍在同一个 worker 中直接读取反馈。
不制造一个虚构 IK 设备，也不把原生驱动内部细节假装成已公开能力。

注册时检查目标存在、完整标识、非空 reason、重复、自依赖和环。
可选的 expected_identity / expected_contract 固定依赖来源和精确契约；不匹配时注册失败。
dev14 生成 binding.dependencies，记录解析后的目标身份、契约及传递绑定 pin。
依赖目标的版本或其下游资源改变会使本能力的 binding_digest 改变；不自动执行依赖。
本轮仅本 Runtime 引用，不做远程解析、自动编排、健康传播或自动降级。
Describe 的能力筛选仍只返回匹配项；解析完整依赖图应获取不带筛选的 Describe。

RoboDojo 的动作声明对同设备 state 的依赖；原生规划器、物理和采集的内部图没有完整公开，
因此 `dependencies_complete=false`。空列表也不能当成已验证的最底层能力。

### 资源

资源使用显式的本地 ControlResource key，默认设备资源可沿用 `Device.instance_id` 作为 key。
公共模型另行声明其稳定 identity、authority 和 sharing，也允许 motor-bus 等非硬件节点资源。
dev14 的 binding.resources 固定完整资源声明；相同 key 换了实际资源或仲裁者也会使绑定失效。
RoboDojo 的声明：

| 能力 | 显式命令资源 |
|---|---|
| left.move_joints / left.move_eef | left、left.gripper |
| right.move_joints / right.move_eef | right、right.gripper |
| left.gripper.set_gripper_position | left.gripper |
| right.gripper.set_gripper_position | right.gripper |
| state / RGB / 深度 / 标定 | 不占控制资源 |

臂动作可能包含夹爪输入，因此即使省略 gripper 也保守保留同侧夹爪资源。
注册时拒绝不存在的资源、重复资源、读取能力占用控制资源。
资源精确匹配，不递归展开父节点，也不自动继承依赖的资源。
新增组合动作必须显式声明全部命令资源。v3 的通用外设 Write 在请求之间按这些资源互斥，实际收尾前不释放。

一个同步批次内，不同目标占用同一资源时，在任何运动前返回 `INVALID_ARGUMENT`。
左臂 + 右臂可作为一个批次；左臂 + 独立左夹爪拒绝，应改为左臂动作的 gripper 字段。
缺少资源声明的旧动作仍由全局互斥保护；空 resources 不代表无副作用或可以并发。

**原生仿真仍不增加并发调度器。** RoboDojo 所有动作共享一个物理环境，且可能保持未选中的臂；
原有 active / reset / stop / close 互斥继续保护整个 worker，并覆盖录像收尾。
这张资源表描述显式命令冲突，不宣称穷尽仿真副作用。
独立注册的外设流可以与原生动作并行；跨进程和跨 Runtime 的共同仲裁不在本轮范围内。

## 实现伪代码

```python
class LeftArm:
    capabilities = {
        "move_eef": Capability(
            definition=existing_eef_schema_and_semantics,
            dependencies=[Dependency("left", "state", reason="measured feedback")],
            resources=["left", "left.gripper"],
        ),
        "state": Capability(definition=existing_state_schema),
    }

class Runtime:
    def register(self, devices, capabilities):
        validate_owners_and_device_tree(devices, capabilities)
        validate_dependency_graph_and_resources(capabilities)
        self.capabilities = freeze_and_fingerprint(capabilities)

    async def execute(self, requests):
        validate_contract_pins_and_batch_resources(requests.first)
        # 原来的动作归属、去重、全局互斥、队列、反馈和录像收尾
        async for event in existing_execute_lifecycle(requests):
            yield event
```

实际实现位于 `rap/declarations.py`；适配器仍在 `profiles.py` 声明能力，
`adapter.py` 与 worker 的执行路径不变。不要求为每只手臂创建 Python 类。

## 客户端例子

```python
from rap.declarations import device_view
from rap.protocol import rap_pb2 as pb

view = device_view(await client.describe())
left = next(d for d in view["devices"] if d["instance_id"] == "left")
cap = left["capabilities"]["move_eef"]

# target_pose 必须根据实测状态、限位和任务要求构造，此处不提供自动执行坐标。
request = pb.WriteInput(request_id="unique-id", sequence=1, targets=[pb.WriteTarget(
    instance_id="left", capability="move_eef", expected_binding_digest=cap["binding_digest"],
    values={"target_pose": target_pose})])
async for event in client.write(iter([request])):
    print(event.operation)
# 状态查询走 Read(robot.operations)，环境操作也编码成能力调用。
```

只查看声明，不发送动作：

```bash
python -m tools.inspect_declarations --address 127.0.0.1:50055
PYTHONPATH=src python tools/inspect_declarations.py --address 127.0.0.1:50056
```

## 验证

`rap/tests/test_declarations.py` 覆盖声明拒绝、稳定哈希、声明快照、真实 loopback gRPC
Describe/执行/动作查询/读取、过期契约、资源冲突、双臂批次、重试与旧请求字段。
RoboDojo 使用 FakeWorker，不代表 GPU 物理验收；验证结果另。
Use the conformance tools to reproduce this check.
