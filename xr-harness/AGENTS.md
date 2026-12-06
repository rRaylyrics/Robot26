# Developing XR Harness

Use this checkout for changes to the integrated stack. Each component is a source directory in the same Git repository. Read the instructions for the component you are working on.

## Robot26 competition deployment

- Run the team Agent, XR Brain, Cerebellum and the read-only monitor on the team member's own laptop. Keep task planning, the garment ledger, and evidence review there. On the xr-harness-windows branch, use native Windows processes for XR Brain, Cerebellum and the OpenSSH relay.
- The laptop runs `ex001_ssh.py laptop` and sends each planned step to the robot's Linux host via SSH. On that host, `docker exec` reaches the official EX001 Client container. The container-side bridge provides SDK observations and launches the official Client, which requests Wall-X inference and executes the returned actions.
- In upstream deployment documentation, the **core host** for this team's profile means the laptop. Use the [Robot26 deployment guide](../docs/架构设计/EX001-XR-Harness小组Agent.md) for this topology.

- The competition operator uses the [native Windows console](DESKTOP.zh.md) on the laptop. Capture the initial goal, garment preset and RTC choice at task start. Surface the published plan events and the actual Client launch arguments with secrets redacted.
- With RTC selected, the official Client starts with `--infer-type async` and `algorithm=training_time_rtc`. The Windows console displays the launch parameters. The Client can fall back to sync under high latency. The bridge does not report the effective mode or fallback events. Both modes use the same physical verification loop after a confirmed stop, using fresh images and measured arm state. Mock coverage verifies parameter forwarding and the launch receipt. End-to-end RTC on hardware is pending.

| Working on | Start here |
| --- | --- |
| Agent behavior, sessions, chat, or XR plugins | [XR Brain AGENTS](xr-brain/AGENTS.md) |
| Application orchestration, HTTP/MCP, or the operator UI | [XR Cerebellum AGENTS](xr-cerebellum/AGENTS.md) |
| Device adapters, native SDK integration, or the RAP protocol | [RAP Runtime AGENTS](rap-runtime/AGENTS.md) |

The root owns the [installer](deploy/) and shared deployment configuration. For installation or troubleshooting, use the [deployment skill](SKILL.md). [Deployment](DEPLOY.md) is the human-facing guide.

## Working across components

- Application and System0 developers use the same [RAP compatibility standard](rap-runtime/docs/adapter-compatibility.md). System0 publishes measured device capabilities and implements their native effects. Applications discover them through Describe and compose behavior through Read and Write. A new System0 that satisfies an existing contract uses the existing application path. When a capability needs new semantics, update the public contract and verify its provider and consumer together.
- For changes to shared contracts, exercise the affected callers and providers together. Verify Describe and Read for device compatibility. For changes to Brain embedding, check the page, authenticated session API, and realtime connection through Cerebellum's `/xxrh/` endpoint.
- Use mock or simulated devices for unattended checks. Physical writes require authorization for the specific device and action.
- `./xr-harness verify` checks the committed component trees used by the installer. During development, follow the relevant component's build and test commands.
- Keep site settings, secrets, and generated deployment data in ignored locations such as `var/`.
