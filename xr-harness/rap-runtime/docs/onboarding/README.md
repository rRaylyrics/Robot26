# RAP onboarding and deployment

English | [中文](README.zh.md)

Choose the path that matches your task.

| Task | Guide and entry point |
| --- | --- |
| Simulator verification | [Start RoboDojo](../../rap/adapters/robodojo/deploy/README.md) and check Describe and Read |
| New endpoint, instance, or calibration for a supported device | [Discover adapters in the current checkout](deploy-existing.md) and read the selected adapter's README |
| New device, environment, or SDK backend | [Add a device](add-machine.md) and follow the selected adapter's development or registration guide |
| Add capabilities to an existing implementation | [Capability reference](../capabilities.md) and [implementation workflow](capability-completion.md) |
| Reuse public contract semantics or publish an active capability | [Capability governance](capability-governance.md) and the [proposal template](contract-proposal-template.md) |
| Complete deployment and acceptance sequence | [End-to-end deployment](end-to-end-deployment.md), with commands from the current backend and CLI parser |
| Archive evidence and compare configurations | `tools/describe_snapshot.py`, `tools/preflight_readonly.py`, and the [pass and fail examples](preflight-examples.md) |
| Record a new instance | Fill in the [record template](onboarding-record-template.md) with the actual instance and observed results |

Verify read-only preflight, declaration registration, write outcomes, physical positioning, task success, and browser media separately. Static fixtures and Mock cover offline behavior. Report missing native prerequisites or required behavior explicitly. For a new task, use the devices and operations authorized for that task.
