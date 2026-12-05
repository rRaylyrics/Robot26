# 设备节点 URL（RAP v3）

设备树节点不等于可控制能力。所有节点都有 URL；只有 Describe 已声明在该节点上的能力才可读取或执行。
关节和夹爪结构节点不会自动继承整臂动作，也不新增单关节驱动。

## 启动

在原 RAP 启动命令后增加 `--node-http-bind 127.0.0.1:50058`，或设置 `RAP_NODE_HTTP_BIND`。
需局域网访问时绑定 `0.0.0.0:50058` 并选择未占用端口。默认不启动 HTTP；它与 gRPC、相机视频流使用独立端口。
容器使用可选 `rap/adapters/robodojo/deploy/compose.nodes.yaml`，显式设置 `NODE_HTTP_PORT`。该入口面向可信网络，不提供身份认证。

## URL

- `GET /rap`：当前设备树，包含所有节点的 URL、父子关系及能力。
- `GET /rap/robot/left`：左臂节点的身份、直接子节点及已有能力定义。
- `GET /rap/robot/left/left.joint1`：关节结构信息（实际关节名以 Describe 为准）。
- `GET /rap/robot/left?capability=state`：只读取该节点的 state。
- `GET /rap/robot/camera.front?capability=rgb`：该相机的一帧；二进制数据使用 protobuf JSON 的 Base64。
- `GET <节点>?capability=<动作能力>`：仅返回定义，不执行。
- `POST <节点>`：调用该节点的一个已声明 write 能力。

每级 URL 使用该节点完整的 `instance_id`（特殊字符百分号编码），关系只取自 `parent_id`，不根据名称猜测拓扑。
响应中的 URL 相对于当前 HTTP 服务；部署在代理路径下时应保留 `/rap` 路由。

POST 示例（仅结构示例，动作字段必须符合当前设备 Schema）：

```json
{
  "capability": "move_joints",
  "values": {"joint_positions": [0, 0, 0, 0, 0, 0]},
  "request_id": "unique-request-id",
  "confirm_write": true
}
```

此示例不是建议执行的机械臂目标。控制输入转成同一套 `RAP.Write`，校验、限位、互斥、取消清理、动作录像及 request_id 去重均由原 Runtime 处理。禁止客户端在结果不确定时换 ID 自动重试；用 Read(robot.operations) 的 query 按 request_id 核对。

HTTP 成功响应仍须检查 `operation.status`；`failed/cancelled` 是动作结果，不冒充成功。
未知节点/能力返回 404，结构节点没有可调用能力；错误参数返回 400，身份冲突返回 409。
只提供单次读取、单批次单节点写入，不复制流式协议；多节点同步和持续流继续走 gRPC。
`Write(robot.control, stop)` 仍为原生执行器作用域，不提供虚构的单节点 Stop。environment 是软件实体，仍属于整个环境。

## 调试器

本仓库节点 HTTP 网关已迁移到 v3。独立 test-tool / MCP 等消费者不在本次修改范围；
其旧 rap.v2 gRPC 调用需要升级后才能访问本分支，不能假定已兼容。

## 验证

`pytest -q rap/tests/test_nodes.py`：真实本地 Mock HTTP → gRPC → Runtime，覆盖所有节点可访问、结构节点拒绝控制、单节点状态/图像、动作参数校验及去重。GPU/物理控制验收独立进行。

二进制单块写入使用 `data`（Base64）和 `encoding`，与 values 二选一；可提供 expected_contract_id。连续音频使用 gRPC Write。
