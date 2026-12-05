# @x2robot/xr-fast-fly

English | [中文](README.zh.md)

Fast-fly is enabled by default and evaluates each new user message in the session. One fast request uses the selected task skill, fresh camera views and robot state to decide whether to dispatch a task, leave motion unchanged, or return control to the original Agent. The original Agent resumes to answer, review and edit the queue. It reuses the same version of the task skill while the full skill remains in its context. A skill update or context compaction that removes the skill prompts a new copy.

Fast-fly uses the current session’s tool grants. When the server exposes only motion actions, the switch shows “Fast-fly: no queue access” and the original Agent handles the message. When the connected platform advertises the `read` operation, one GET to `/agent-surface` collects robot state, current camera images, device capabilities and settings together. Older servers use four parallel GET requests. Before submitting a queue, fast-fly checks state and device again. The original Agent receives fresh evidence after the decision. Missing or over-budget images are shown as missing.

With Workspace Write selected and fast-fly on, the first queue starts without a separate approval prompt. File modifications continue to use the session’s workspace sandbox.

See the [suite guide](../../README.md) for installation, configuration, model/token effects, verification and deployment limitations.
