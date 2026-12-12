# EX001 项目约定

- 从本分支根目录开发。保留现有 MCP、Bridge 和官方 Client 的职责边界，不引入旧 XR Harness、standalone-agent 或 GUI。
- Agent 负责决策和旁路监督。官方 Client 连续调用 Wall-X，避免逐个 32 帧动作块等待 Agent 审批。SDK 负责精细控制，禁止两个控制源同时写入。
- 参考 docs/赛事资料/自变量-原子动作参考.xlsx 推测适用能力，按真机记录修正。指令 pick up the towel 曾引发重复折叠，指定左臂抓左边也不可靠。
- 离线验证使用 tests/smoke_stdio.py。明确区分离线结果与真机验证。旧项目不依赖本分支，切勿误操作旧工作区。
