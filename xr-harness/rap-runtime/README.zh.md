# RAP Runtime

[English](README.md) | 中文

RAP Runtime 实现 Robot Agent Protocol（RAP），为 [XR Harness](../README.zh.md) 的 System 0 提供设备接口。它通过统一的 gRPC 接口开放机器人、传感器和仿真环境的能力，让上层应用能够发现并调用设备，而无需引入厂商 SDK。

适配器封装设备或仿真器已有的能力，声明输入输出、单位、坐标系和完成条件，并返回原生故障和实测反馈。只有在履行公开接口契约确有必要时才补充实现。设备限位由原生系统执行，任务是否重试或结束由应用决定。详见[原生能力与 RAP 的职责](docs/adapter-compatibility.md#native-capability-boundary)。

## 架构

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/rap-runtime-architecture.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/rap-runtime-architecture-light.png">
  <img alt="RAP Runtime 架构" src="docs/assets/rap-runtime-architecture.svg">
</picture>

gRPC 服务将请求交给能力路由和校验模块；公共运行机制管理控制权、操作状态和数据传输；适配器负责具体设备的执行与观测。结果通过同一套协议返回，上层应用无需依赖适配器内部实现。

## 三类协议操作

| 操作 | 用途 |
| --- | --- |
| **Describe** | 发现设备及其能力，读取参数格式、调用要求和当前可用状态。 |
| **Read** | 获取状态与观测快照，或订阅已声明的数据能力；也可查询操作状态。 |
| **Write** | 向可写能力提交结构化指令或数据流，并接收操作反馈。 |

运行时根据能力声明校验请求，管理资源占用和操作生命周期。读取通道限制缓存与传输开销，受支持的取消操作会等待设备收尾。请求被受理与实际完成是不同状态，调用方需要依据能力的完成语义和最终结果进行判断。

## 适配器与扩展

适配器负责原生 SDK 调用、设备布局、坐标与单位映射，以及仿真环境接入，只声明已经实现的能力。新增硬件或仿真器时，实现对应适配器，并通过公开 RAP 接口验证行为；上层仍使用 Describe、Read 和 Write 访问设备。

## RoboDojo 仿真

按 [RoboDojo 部署指南](rap/adapters/robodojo/deploy/README.zh.md)启动 RAP，验证 Describe 和 Read。适配器开发见 [AGENTS.md](AGENTS.md)。

## 参考

- [RAP 协议](docs/protocol.md)
- [能力与声明](docs/capabilities.md)
- [适配器和目录布局](docs/repository-layout.md)
- [一致性验证](docs/conformance.md)
