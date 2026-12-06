<p align="center">
  <a href="docs/assets/readme-cover.svg"><picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-cover.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/readme-cover-light.png">
    <img src="docs/assets/readme-cover.svg" alt="X Square Robot · XR Harness · A harness for robot agents." width="100%">
  </picture></a>
</p>

<p align="center">
  <strong>English</strong> | <a href="README.zh.md">中文</a>
</p>

**XR Harness is an open-source agent harness for robotics.** It provides model integration, task context, robot tools, and execution feedback to connect reasoning and planning with action execution. An agent can use scene observations to plan toward the user's goal, act through VLA models or native device capabilities, and adjust subsequent steps based on the results.

**Developer Preview.** XR Harness is currently available as an open-source developer preview. We will continue to improve its capabilities, performance, and reliability through ongoing updates. We welcome developers and researchers to explore XR Harness, share feedback, and contribute to its development.

## Robot26 competition profile

On the xr-harness-windows branch, the [native Windows console](DESKTOP.zh.md) starts XR Brain and Cerebellum as Windows processes. System 2 plans each garment action and verifies the physical outcome on the laptop. Windows OpenSSH reaches the official EX001 Client container through Docker on the robot’s Linux host. That Client requests Wall-X inference and executes the returned actions. Use the [team deployment guide](../docs/架构设计/EX001-XR-Harness小组Agent.md) for EX001.

With RTC selected, the official Client starts with `--infer-type async` and `algorithm=training_time_rtc`. The Windows console displays the launch parameters. The Client can fall back to sync under high latency. The bridge does not report the effective mode or fallback events. Both modes use the same physical verification loop after a confirmed stop, using fresh images and measured arm state. Mock coverage verifies parameter forwarding and the launch receipt. End-to-end RTC on hardware is pending.

## Upstream XR Harness

**Explore with a coding agent.** We recommend using a coding agent to explore this repository, understand the architecture, and adapt XR Harness to your robot and tasks. Have it start with [AGENTS.md](AGENTS.md).

**Agent prompt for connecting a robot or simulator**

```plaintext
Connect my current robot or simulation environment to XR Harness. Complete RAP setup, platform registration, and connection checks so I can use the device from the platform.

Source and onboarding documentation: https://github.com/X-Square-Robot/xr-harness

Execute every step that is ready. Ask me only when essential information is missing.

1. Read AGENTS.md, SKILL.md, and rap-runtime/docs/onboarding/. Inspect the device, SDK, runtime environment, existing services, and network. Prefer an existing RAP instance or a supported adapter.
2. If deployment is needed, follow the adapter’s deployment guide. Start RAP with a stable runtime_id, a separate data directory, and an address reachable from the platform. Preserve existing services, configuration, and calibration.
3. Use Describe and Read to verify device identity, capabilities, measured state, and data freshness. If cameras are available, verify actual images and playback in the platform.
4. Register RAP automatically through the APIs supported by the running platform. Verify discovery and select this device as the execution device. If a master input device is available, configure it according to its actual capabilities.
5. Preserve the platform’s existing model configuration and check compatibility between the selected model and the device’s action interface. Report any missing model, credential, calibration, or execution capability.
6. Open the platform and verify device selection, state readings, camera playback, and the Agent connection. Perform physical motion only within my explicitly authorized scope.

Finish with a brief report: platform link, device name and RAP address, checks passed, remaining blockers, and commands to start and stop the services created for this setup.
```

## News

- [2026-11-23] XR Harness supports the [RoboDojo simulation environment](rap-runtime/rap/adapters/robodojo/README.md) and [WALL X through its public MaaS API](xr-cerebellum/docs/reference/VLA_BACKENDS.md).

<a id="demo"></a>

## XR Harness in Action

| Understand the scene, resolve the goal | Carry a goal across multiple steps | Revise the plan when the route fails |
| :--- | :--- | :--- |
| [<img src="docs/assets/message-walkthrough.jpg" alt="XR Harness reveals and follows a hidden message" width="260">](docs/assets/message-walkthrough.mp4) | [<img src="docs/assets/cleanup-walkthrough.jpg" alt="Table cleanup with XR Harness" width="260">](docs/assets/cleanup-walkthrough.mp4) | [<img src="docs/assets/tower-walkthrough.jpg" alt="XR Harness revises a transfer route around a cup tower" width="260">](docs/assets/tower-walkthrough.mp4) |
| The robot uncovers a hidden note on the table, then follows its drawing to place an apple in a basket. XR Harness infers the intended object and destination from newly revealed visual information, filling in the details of an open-ended request and **turning scene clues into an executable plan**. | The robot cleans a cluttered table by collecting fruit, organizing loose objects, and stacking plates. XR Harness **turns a single, open-ended request into a complete workflow**: reasoning about the scene, planning the sequence, and using execution feedback to decide what comes next while preserving the user's goal and constraints. | The robot places a red marker on a plate without disturbing the nearby cup tower. XR Harness **uses execution feedback** to replace an unworkable far-side handoff with a near-side route, **adapting the plan** while preserving the placement goal and the requirement to keep the tower undisturbed. |

<a id="features"></a>

## What You Can Do with XR Harness

- **Scene-grounded Task Execution** — Turn natural language goals into physical actions by understanding the scene, identifying relevant objects, and reasoning about the robot's capabilities.
- **Closed-loop Robotic Workflows** — Enable agents to observe execution results, recover from failures, and adapt their actions as the environment changes.
- **Custom Robot Applications** — Integrate your own models, tools, and robot platforms to build agents for different tasks and environments.

<a id="quick-start"></a>

## Quick start

**1. Prepare the core.** You need Python **3.12+**, Node.js **24.9+**, pnpm, and [native build tools](xr-brain/docs/development.md). Configure an image-capable model API to use the agent with camera observations. You can leave the RAP address blank to start with an empty device list, then follow [RAP onboarding](rap-runtime/docs/onboarding/README.md) to connect a robot or simulator. For a simulator check, follow the [RoboDojo deployment guide](rap-runtime/rap/adapters/robodojo/deploy/README.md) and keep `rap.select` off while verifying the connection.

**2. Configure and launch.** From the repository root:

```sh
./xr-harness verify
./xr-harness configure --config var/site.json
./xr-harness install --config var/site.json
./xr-harness doctor --config var/site.json
```

**3. Open the workspace.** With the default configuration, visit **[http://127.0.0.1:5006](http://127.0.0.1:5006)**. Cerebellum embeds Brain through `/xxrh/`; Brain's default service port is 5008.

VLA task execution also needs a compatible action-model service and completion-checking configuration. See [Deployment](DEPLOY.md) for model configuration, device requirements, and verification before running a real task.

<details>
<summary>Start and stop an installed core</summary>

```sh
./xr-harness start
./xr-harness stop
```

Keep site settings, credentials, and runtime data in ignored locations such as `var/`.

</details>

<a id="how-it-works"></a>

## How it works

XR Harness connects model reasoning and planning, VLA action generation, and robot control into a closed loop for multi-step tasks. One robot agent spans three systems:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture.gif">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.gif">
  <img alt="XR Harness architecture: one agent across System 2, System 1, and System 0" src="docs/assets/architecture.svg">
</picture>

| Component | What it does | Setup |
| --- | --- | --- |
| **System 2**<br>**[XR&nbsp;Brain](xr-brain/README.md)** | Interprets the user’s goal from scene observations, plans task steps and their constraints, and revises the plan using execution feedback. | [Brain deployment](xr-brain/DEPLOY.md) |
| **System 1**<br>**[XR&nbsp;Cerebellum](xr-cerebellum/README.md)** | Coordinates each step with action models such as WALL-OSS-1.0 and native tools. **Watcher** checks whether the step is complete; **Monitor** reports scene changes and alerts. | [Cerebellum deployment](xr-cerebellum/DEPLOY.md) |
| **System 0**<br>**[RAP&nbsp;Runtime](rap-runtime/README.md)** | Connects robot controllers and sensors through RAP (Robot Agent Protocol), exposing device capabilities, executing operations, and returning observations and device status. | [RAP onboarding](rap-runtime/docs/onboarding/README.md) |

Feedback from execution returns to System 2, allowing it to adjust current and upcoming instructions as the scene changes while keeping the overall goal and constraints in view.

<a id="extend"></a>

## Build on XR Harness

The agent runtime, application platform, and device runtime are included in this repository. Start with the extension point you need:

| I want to… | Start here |
| --- | --- |
| Customize how the agent plans and writes instructions | [Task planning skill](xr-brain/contrib/xr-agent-plugin/packages/xr-preset/skills/xr-task-instructions/SKILL.md) |
| Add agent tools or change the agent composition | [XR plugin suite](xr-brain/contrib/xr-agent-plugin/README.md) |
| Connect an action-model service | [Action-model integration](xr-cerebellum/docs/reference/VLA_BACKENDS.md) |
| Add a robot or simulator | [Device adapters](rap-runtime/docs/onboarding/add-machine.md) |
| Integrate another application | [Platform MCP](xr-cerebellum/docs/reference/PLATFORM_MCP.md) · [Run API](xr-cerebellum/docs/reference/RUN_API.md) |

## Contributing

We welcome device adapters, model integrations, task examples, and documentation improvements. Follow the [development instructions](AGENTS.md) and the relevant component guide. Include enough configuration and validation detail to reproduce your result.

## Acknowledgments

XR Brain builds on [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness). Its upstream code retains the [MIT license and DeepSeek copyright notice](xr-brain/LICENSE). See [third-party notices](xr-brain/THIRD_PARTY_NOTICES.md) and [XR plugin attribution](xr-brain/contrib/xr-agent-plugin/ORIGINS.md).
