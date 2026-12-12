# EX001 项目约定

- 从本分支根目录开发。保留现有 MCP、Bridge 和官方 Client 的职责边界，不引入旧 XR Harness、standalone-agent 或 GUI。
- Agent 负责决策和旁路监督。官方 Client 连续调用 Wall-X，避免逐个 32 帧动作块等待 Agent 审批。SDK 负责精细控制，禁止两个控制源同时写入。
- 比赛任务先读 [共用指南](docs/Agent操作指南.md)，调用 ex001_case_policy 获取本轮分项、预算与能力证据。能力以 [组员实测](docs/VLA能力表.md) 为准，N/A 不补测。不得凭抓巾口令推断悬空或保持能力。
- 离线验证使用 tests/smoke_stdio.py。明确区分离线结果与真机验证。旧项目不依赖本分支，切勿误操作旧工作区。
