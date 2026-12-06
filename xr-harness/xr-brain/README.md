# XR Brain

English | [中文](README.zh.md)

XR Brain is the System 2 component of [XR Harness](../README.md). It uses a vision-language model (VLM) to interpret the user's goal, inspect the scene, and plan robot operations. As the task runs, it receives observations and execution feedback, reviews the plan, and decides what to do next.

Built on DeepSeek Harness, Brain combines model access, sessions, tools, and a chat interface with XR-specific planning and robot integration plugins. The user goal, tool results, and new observations stay available to the Agent as the task progresses.

For Robot26, this Brain service runs on the operator’s laptop and provides garment planning, evidence review and task events to the [Windows console](../DESKTOP.zh.md). The EX001 tools dispatch planned actions to the official Client through the laptop SSH relay. See the [team deployment and RTC status](../README.md#robot26-competition-profile).

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/xr-brain-architecture.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/xr-brain-architecture-light.png">
  <img alt="XR Brain architecture" src="docs/assets/xr-brain-architecture.svg">
</picture>

The Agent loop assembles context for the VLM, executes the tools it requests, and brings their results into the next step. Robot tools connect to Cerebellum through MCP. Feedback from an accepted run is routed back to the session that started it, so the Agent can review execution while the task is still running.

## Core responsibilities

- **Task planning.** XR planning skills guide how goals become executable instructions, including object references, ordering, and constraints that must hold throughout an operation.
- **Context and sessions.** Conversation history, tool results, and scene observations inform subsequent model calls. The XR integration manages visual context and associates feedback with the relevant run.
- **Robot tool access.** The Agent uses the tools exposed by Cerebellum to observe the scene, inspect device capabilities, submit tasks, and revise instructions. Writes follow the current session's permissions and platform control rules.
- **Execution review.** Task progress, completion reports, scene alerts, and periodic observations can wake the originating session. The Agent can continue, request more evidence, or revise current and pending steps; a run receipt alone does not establish physical completion.

<a id="run"></a>

## Install and configure

Use a single XR Harness checkout for Brain, Cerebellum, and RAP Runtime. The Brain-only setup also uses the `xr-brain/` directory in that checkout.

- For a first installation of the full stack, follow the [XR Harness deployment guide](../DEPLOY.md#first-installation).
- To run Brain separately or configure its model provider, profile, Cerebellum connection, or local SenseVoice input, follow the [XR Brain deployment guide](DEPLOY.md).

In a full-stack deployment, open Brain from Cerebellum. For a standalone instance, use the URL printed at startup. Read the [runtime safety guidance](SAFETY.md) before enabling tools or connecting to a device.

<a id="run-from-source"></a>

### Run from source

To use the XR profile and plugins, follow [standalone installation](DEPLOY.md#standalone-installation). For the base runtime used in the plugin development tutorials, run the [setup tutorial](docs/development.md#setup-tutorial) and [build and launch from source](apps/cli/reference/README.md#source-execution) from `xr-brain/`.

## Develop XR Brain

Start with the [XR plugin suite](contrib/xr-agent-plugin/README.md) for XR-specific extensions and the [architecture guide](docs/architecture.md) for the underlying runtime. Contributors and coding agents should follow [AGENTS.md](AGENTS.md). For deployment and troubleshooting, see [SKILL.md](SKILL.md).

## Upstream and third-party licenses

XR Brain builds on [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness). The upstream code carries the [MIT License and DeepSeek copyright notice](LICENSE). See the [third-party notices](THIRD_PARTY_NOTICES.md) for dependency licenses and [source attribution](contrib/xr-agent-plugin/ORIGINS.md) for XR plugin contributions.
