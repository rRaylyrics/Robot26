# @x2robot/xr-cerebellum

English | [中文](README.zh.md)

Platform connection management, probing, hot switching and the task entrypoint. Dynamic tool registration belongs to xr-agent.

Open **XR Embodied Platform** in the Harness plugin list. Filter the connected server’s catalog by name, operation or argument. Expand a tool to see its purpose, operations and required inputs. When `platform` advertises `read`, its row includes a single request for platform status, task context and camera images. Refresh reads the catalog. Each task’s profile and permissions determine which tools and operations it can use.

The Brain trajectory reads Cerebellum recording intervals, finalization status and replay addresses by session ID. XR tools associate recording starts with the session that executes the tool.

See the [suite guide](../../README.md) for installation, configuration, model/token effects, verification and deployment limitations.

Alongside the platform, Brain serves the configured default vision model for ordinary Link judgments and Monitor when they leave their model settings blank. The managed stack authenticates these loopback requests, and Brain resolves the provider and credential for each call.
