# Developing XR Harness

Use this checkout for changes to the integrated stack. Each component is a source directory in the same Git repository. Read the instructions for the component you are working on.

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
