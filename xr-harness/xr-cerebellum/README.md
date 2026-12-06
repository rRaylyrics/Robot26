# XR Cerebellum

English | [中文](README.zh.md)

XR Cerebellum is the System 1 component of [XR Harness](../README.md). It turns task instructions into managed runs, coordinates action models and device operations, and returns execution evidence to XR Brain. It also provides the web workspace for configuring connections, observing tasks, and inspecting results.

Cerebellum connects to robot and simulator capabilities through RAP. Model adapters prepare inputs and interpret action-model outputs; device execution uses the capabilities declared by the selected RAP instance. Vendor SDKs and hardware implementation remain in RAP Runtime.

For Robot26, Cerebellum runs on the operator’s laptop. The profile contributes garment planning criteria through the agent run planner and guards against competing control paths while the official EX001 Client owns execution. See the [team deployment and RTC status](../README.md#robot26-competition-profile).

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/xr-cerebellum-architecture.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/xr-cerebellum-architecture-light.png">
  <img alt="XR Cerebellum architecture" src="docs/assets/xr-cerebellum-architecture.svg">
</picture>

XR Brain submits tasks and reads feedback through MCP; the operator workspace uses the platform's HTTP APIs. Both work with the same run state. During a run, Cerebellum coordinates execution, observations, step judgments, and scene reports, then makes the results available to the UI and the originating Brain session.

## Core responsibilities

- **Run coordination.** Manage instruction queues, execution state, plan revisions, pause and stop, and operator takeover. Plan changes are checked against the active run and control state.
- **Action execution.** Supply instructions, images, and robot state to compatible action-model services such as WALL-OSS-1.0. Convert model outputs into supported RAP operations, and expose native device tools for other operations.
- **Watcher and Monitor.** Watcher evaluates the active step and supplies completion or problem judgments. Monitor summarizes changes in the scene over a time window and sends reports or alerts. Their outputs support step progression and further planning.
- **An observable workspace.** Bring Agent conversations, cameras, task state, judgments, and logs into configurable cards. Keep run records and, when enabled, recorded media for review and replay.

## Run with XR Harness

Use the XR Harness installer to build the web application, configure the services, and connect a RAP Runtime instance. By default, the platform listens on port 5006.

For platform settings, see [Deployment](DEPLOY.md). For development, start with [AGENTS.md](AGENTS.md).

## Interfaces

- [Platform MCP](docs/reference/PLATFORM_MCP.md)
- [Run API](docs/reference/RUN_API.md)
- [Agent Run API](docs/reference/AGENT_RUN_API.md)
- [RAP integration](docs/reference/RAP.md)
- [Watcher contract](docs/reference/WATCHER_CONTRACT.md)
