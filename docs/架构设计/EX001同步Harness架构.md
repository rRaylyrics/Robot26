# EX001 同步 Harness 架构

量子一号 Pro 运行官方 EX001 Client，笔记本运行 `harness_example.py`，赛方 Wall-X API 负责动作推理。当前版本使用同步推理，任务指令来自官方 Client 的 `--instruction`。接入依据是现场推理教程第四章的 Quanta X1 Pro 启动说明和第五章第 1–8 节的 Harness 示例。 [现场推理教程](<../赛事资料/Wallx API + 推理教程.pdf>)

## 部署

| 位置 | 组件 | 职责 |
| --- | --- | --- |
| 机器人 | 官方 EX001 Client | 采集正面和左右腕画面、读取双臂状态、插值并执行动作。 |
| 笔记本 | `harness_example.py` | 监听 Client 连接、调用 Wall-X、校验并转发动作。默认监听 `0.0.0.0:8001`。 |
| 赛方服务 | Wall-X API | 根据指令和本轮观测预测 32 帧双臂动作。 |

先在笔记本启动 Harness，再在机器人 Client 容器内用官方 `start_ex001.sh` 启动同步推理。将 `--model-address` 指向机器人容器可达的笔记本地址，例如 `ws://192.168.1.20:8001`。使用 `public_v2` 和 `normalization=provided`，按实物选择 G 或 H 夹爪。赛方 API Key 由笔记本用于上游 WebSocket 鉴权。 [启动说明](../../README.md#启动)

## 同步推理流程

```mermaid
sequenceDiagram
    participant C as 官方 EX001 Client
    participant H as 笔记本 Harness
    participant W as 赛方 Wall-X
    C->>H: 主动建立 WebSocket 连接
    H->>W: 建立上游 WebSocket 连接并鉴权
    W-->>H: metadata
    H-->>C: 原样转发 metadata
    loop 每轮同步推理
        C->>H: 任务指令与实时观测
        H->>W: 校验并转发本轮请求
        W-->>H: 预测的 32 帧双臂动作
        H-->>C: 校验后返回完整动作
        Note over C: 插值执行动作，再采集下一轮观测
    end
```

- 两侧使用二进制 MessagePack / NumPy。请求沿用 Client 的 `instruction`，保留三路图像和当前双臂状态。
- Harness 校验响应的 `embodiment`、每臂位置和 RPY 的 `[32, 3]` 形状、夹爪的 `[32]` 形状、有限值和夹爪范围。通过校验后，完整回复经原 Client 连接返回。
- 上游显式错误回复原样传回 Client，动作校验失败时结束转发会话。收到动作块只表示一轮预测已返回，任务结果需结合机器人实际执行情况判断。正常结束时先停止 Client 推理，再退出 Harness。 [示例代码](../../harness_example.py)
