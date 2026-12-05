# Shared maintenance and development tools

English | [中文](README.zh.md)

These commands cover the public protocol, contracts, declarations, and cross-adapter policies. From `rap-runtime/`, with RAP installed in your development environment, run `python tools/<name>.py --help` where supported. Backend-specific commands live with their adapters.

| File | Purpose |
| --- | --- |
| `check_repository_layout.py` | Verify documented source responsibilities and the ownership of model configuration, tools, and tests. |
| `benchmark_read_fanout.py` | Run `python -m tools.benchmark_read_fanout` to launch a synthetic loopback service and compare shared and independent sampling and capacity without connecting to a device. |
| `describe_snapshot.py` | Archive raw JSON and a SHA-256 manifest using Describe only. Existing files are protected from overwrite. |
| `preflight_readonly.py` | Compare archived declarations offline against explicit instance, capability, and unit expectations. |
| `inspect_declarations.py` | View declarations from a running RAP service without writes. |
| `generate_proto.py` | Regenerate messages and gRPC bindings from the public RAP proto. Running it generates files directly. |
| `policy_config_template.py` | Read declarations and generate calibration templates that require filling in before execution. |
| `portable_dual_arm_policy.py` | Exercise a fixed public contract across backends. The default is read-only. `--execute` enables writes. |
| `verify_debug.py` | Verify Test Tool discovery and reads from HTTP through RAP without writes. |
| `build_map_catalog.py` | Export a RoboDojo MAP from a saved v3 Describe response. |

## Adapter tools

- [RoboDojo](../rap/adapters/robodojo/README.md) provides `python -m rap.adapters.robodojo.tools.probe`, `verify_public_model`, `verify_camera_group`, and `dual_arm_demo`.

`verify_readonly` issues no actions. RTC, dual-arm demos, native bundle probes, and the probe with `--exercise` can issue writes or advance physics. Check the command's documentation and specific authorization before running it.
