# RAP Runtime

English | [中文](README.zh.md)

RAP Runtime implements the Robot Agent Protocol (RAP), providing the device interface used by System 0 in [XR Harness](../README.md). It exposes the capabilities of robots, sensors, and simulation environments through a common gRPC interface, so applications can discover and use a device without importing its vendor SDK.

Adapters wrap existing device or simulator capabilities. They declare inputs, outputs, units, frames, and completion conditions, and report native faults and measured feedback. An adapter adds behavior only when needed to fulfill a declared contract. The native system enforces device limits. The application decides whether to retry or end a task. See the [adapter implementation guidelines](docs/adapter-compatibility.md#native-capability-boundary).

For the Robot26 competition robot, use the [official EX001 Client deployment](../README.md#robot26-competition-profile). The RAP documentation below covers the general XR Harness device and simulator integration.

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/rap-runtime-architecture.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/rap-runtime-architecture-light.png">
  <img alt="RAP Runtime architecture" src="docs/assets/rap-runtime-architecture.svg">
</picture>

The gRPC service passes requests to capability routing and validation. Shared runtime mechanisms manage control ownership, operation state, and data delivery; adapters implement device-specific execution and observation. Results return through the same protocol, keeping application code independent of adapter internals.

## Three protocol operations

| Operation | Purpose |
| --- | --- |
| **Describe** | Discover devices and their capabilities, schemas, requirements, and current availability. |
| **Read** | Obtain a snapshot or subscribe to declared state and observation capabilities; query operation status. |
| **Write** | Submit structured commands or data streams to writable capabilities and receive operation feedback. |

The runtime checks requests against capability declarations and manages resource ownership and operation lifecycles. Read delivery is bounded, and supported cancellation paths wait for device cleanup. A request being accepted is distinct from physical completion; callers must inspect the capability's completion semantics and final result.

## Adapters and extension points

Adapters own native SDK calls, device layouts, coordinate and unit mappings, and simulator integration. Only implemented capabilities are declared. To add hardware or a simulator, implement its adapter and verify its behavior through the public RAP interface; application-side access continues to use Describe, Read, and Write.

## RoboDojo simulator

Follow the [RoboDojo deployment guide](rap/adapters/robodojo/deploy/README.md) to launch RAP and check Describe and Read. For adapter development, start with [AGENTS.md](AGENTS.md).

## Reference

- [RAP protocol](docs/protocol.md)
- [Capabilities and declarations](docs/capabilities.md)
- [Adapters and directory layout](docs/repository-layout.md)
- [Conformance](docs/conformance.md)
