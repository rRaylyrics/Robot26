# Developing XR Cerebellum

Cerebellum owns application orchestration, HTTP/MCP, and the operator UI in the XR Harness checkout.

| Working on | Start here |
| --- | --- |
| Application service or HTTP/MCP | `cerebellum/platform/`, `cerebellum/client/`, and [interface references](docs/reference/) |
| Operator UI | `web/` and [Web internationalization](docs/web-i18n.md) |
| Device discovery or binding | [RAP integration](docs/reference/RAP.md) and [System0](docs/reference/SYSTEM0.md) |

Discover devices with RAP Describe and use the public Read and Write operations. Hardware and vendor SDK implementation belongs in RAP Runtime. Keep platform negotiation declaration-driven under the [RAP adapter compatibility standard](../rap-runtime/docs/adapter-compatibility.md).

Use [Development](docs/development.md) for build and test commands. For changes shared by the platform and Web UI, verify both sides. Use simulated or mock devices for unattended regression tests. Keep private addresses, credentials, and operator recordings outside tracked files.

For installation or configuration tasks, use the [Cerebellum skill](SKILL.md).
