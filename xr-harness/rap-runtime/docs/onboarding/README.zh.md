# 接入与部署导航

[English](README.md) | 中文

状态：当前工作流入口。按任务选择一条路径；不需要把所有指南或历史案例依次读完。

| 任务 | 读取与实际入口 |
|---|---|
| 仿真验证 | [启动 RoboDojo](../../rap/adapters/robodojo/deploy/README.zh.md)，检查 Describe 和 Read |
| 已支持机型的新 endpoint/实例/标定 | [从当前 checkout 发现适配器](deploy-existing.md)，再读选中适配器的 README |
| 新机型、环境或 SDK 后端 | [新机型接入](add-machine.md)，再读选中适配器的开发或注册文档 |
| 已有实现补齐能力 | [能力参考](../capabilities.md)、[补齐流程](capability-completion.md) |
| 公共契约语义复用或 active 发布 | [治理](capability-governance.md)；发布提案可用 [模板](contract-proposal-template.md) |
| 完整安装/验收检查顺序 | [端到端流程](end-to-end-deployment.md)，具体命令以当前后端/parser 为准 |
| 归档与配置对账 | `tools/describe_snapshot.py`、`tools/preflight_readonly.py`；[红/绿示例](preflight-examples.md) |
| 保存新实例记录 | [记录模板](onboarding-record-template.md)，填本次真实对象和结果 |

只读预检、声明注册、写入结果、物理到位、任务成功及浏览器媒体是不同层次。静态目录/Mock 只覆盖离线范围；原生条件或关键语义缺失时说明具体缺项。新任务沿用会话明确授权的对象和范围，历史案例没有授权作用。
