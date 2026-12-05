# Cerebellum backend

English | [中文](README.zh.md)

See the component [README](../README.md), [DEPLOY](../DEPLOY.md), and [SKILL](../SKILL.md) for startup and deployment. This directory holds the platform application.

| Location | Purpose |
|---|---|
| `client/`, `platform/` | Single-process HTTP/WebUI, MCP, tasks, evaluation, observation, data, recording, and replay |
| `robot/` | Application-side RAP transport and protocol, and VLA transport |
| `robot_mcp/` | Standalone MCP delivery and compatibility entry points |
| `plugins/` | Declarative extensions, registries, and optional features. Discover actual device support through RAP. |
| `motion/`, `adapter/`, `bindings/`, `machine_profiles/` | Task and trajectory handling, inputs, and compatibility layers. Add new hardware implementations in `rap-runtime/` in the XR Harness checkout. |
| `scripts/` | Startup and shutdown, task cards, and platform CLI |
| `tools/` | [Configuration validation, offline evaluation, and acceptance tools](tools/README.md) |
| `configs/` | Startup templates without credentials. Store site settings in private data roots. |
| `deploy/`, Dockerfiles, and Compose files | Platform images and deployment configuration. The root scripts forward to these implementations. |
| Module `tests/` | Tests, synthetic data, and [compatibility fixtures](platform/tests/fixtures/README.md) |

The backend connects to RAP v3 from the `rap-runtime/` component. Cerebellum owns master and slave selection, model negotiation, and tasks.

See the [interface reference](../docs/reference/) for protocol contracts.
