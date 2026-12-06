# Developing RAP Runtime

RAP owns the public device protocol, shared runtime mechanisms, and device or simulator adapters in the XR Harness checkout.

Robot26’s competition EX001 connection uses the [official Client bridge](../AGENTS.md#robot26-competition-deployment). Use the RAP adapter instructions below for generic devices and simulation.

| Working on | Start here |
| --- | --- |
| Native SDK or simulator behavior | The selected adapter under `rap/adapters/` and the [adapter guide](docs/platform-adapters.md) |
| Shared runtime and service | `rap/runtime.py`, `rap/service.py`, and the [repository layout](docs/repository-layout.md) |
| Public protocol and capabilities | `rap/protocol/`, [the protocol guide](docs/protocol.md), and [capability declarations](docs/capability-declarations.md) |
| New adapter or device | [Add a machine](docs/onboarding/add-machine.md) |

Keep public capability declarations independent of vendor internals. Preserve the protocol contract and verify state, media, errors, and action completion semantics for the affected adapter. Run the applicable adapter or shared runtime tests. Use [conformance](docs/conformance.md) for public contract changes and check affected Cerebellum consumers.

Follow the [RAP adapter compatibility standard](docs/adapter-compatibility.md) whenever an adapter or platform caller changes discovery, binding, conversion, or execution. Keep site-specific configuration outside adaptation logic.

Use Describe and Read for device connectivity. Physical writes require authorization for the specific device and action. Keep site configuration, credentials, and machine evidence outside tracked files.

For installation and instance configuration, use the [RAP skill](SKILL.md).
