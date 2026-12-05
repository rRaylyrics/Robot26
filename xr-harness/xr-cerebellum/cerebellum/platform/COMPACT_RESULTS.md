# 可选的模型回执精简模式

本模式复用原版 MCP 工具名称、参数 schema、HTTP 调用和 RAP 执行器，只改变返回给模型的 JSON 表示。默认 `full` 保持原版返回；平台网页和 HTTP/RAP 原始返回不受影响。

## 启用

平台自带 `/mcp`（本次主要入口）：

```bash
export CEREBELLUM_MCP_RESULT_DETAIL=compact
export CEREBELLUM_MCP_RECEIPT_DIR=/data/cerebellum/mcp-receipts
```

平台启动时配置环境变量；默认 full。无需另起服务或换 Agent 循环。
此选项针对原平台 core/dynamic RAP 工具；新版 Robot MCP 自有回执不再重复处理。

独立 stdio/HTTP MCP：

在本机或部署目录使用已安装 MCP 依赖的 Python：

```bash
python cerebellum/platform/platform_mcp.py \
  --url http://127.0.0.1:5006 \
  --transport stdio \
  --result-detail compact \
  --receipt-dir /absolute/path/to/this-run/receipts
```

去掉最后两项或设置 `--result-detail full` 即回到原版输出。动态设备工具仍由原版配置决定；需要固定通用平台工具时，可使用已有的 `--no-rap-tools`。本选项不关闭 DSH 工具、不修改模型、图片预算或动作确认流程。

## 一次查询返回完整动作规则

`rap(op="profiles")` 或 `rap(op="describe")` 第一次返回就包含所有能力的完整 input/output schema、semantics 和原有定义字段。坐标、单位、姿态顺序、控制点、步数预算、夹爪含义、完成条件和碰撞范围都保留，不需要再查一次。

相同定义只列一次；各实例的 `definition_ref` / `contract_ref` 引用**同一回执**里的 `capability_definitions`。profiles 中重复的动态工具 schema 可引用同一回执中的契约字段。这是同一条 JSON 内的去重，不是需要再次访问的资源链接。不同定义不会合并，未来新增的规则字段也保留。

已撤销早期试版的“默认只给能力目录、按 params.targets 再读契约”逻辑及查询提示。结果不再筛掉未选择能力的规则，原生后端对参数的处理保持不变。

能力回执的 MCP 文本使用无缩进 JSON，structuredContent 保留相同完整对象，避免纯格式空白触发 Harness 截断。对已保存的 19 个能力核验：describe 实际文本 42,424 字符，profiles 45,708 字符，均低于此版 Harness 已观察到的 50,000 字符门槛。能力增加后需要重新核对，不能保证任意服务的全部定义都能容纳。

## 动作、观测与二进制回执

- 保留执行结果、错误、拒绝/部分执行、到位误差、测量状态、预算、碰撞反馈和用于恢复查询的标识。
- 原样保留 `completion=commands_sent` 与 `target_reached=false` 等区别，不把命令成功当作任务成功。
- 只移除外层与内层值完全相同的重复标识；值冲突时两份保留。
- 将 recording 中的 manifest/directory/files/keyframes 存档清单移出模型正文，保留录像状态、数量、错误和警告。
- 图片元数据不重复携带文件路径、哈希、字节数；保留相机、帧、时间、引用等。MCP 原生图片块保持原对象，不改变内容、数量或顺序。
- 大段明确标识为 Base64 的二进制字段移入完整回执，保留类型、尺寸、单位等相邻元数据。完整 schema 不做这种替换。
- 未识别的反馈字段保留；简洁表示不更短时返回原文。

## 完整回执与故障处理

发生精简的 JSON 返回 `full_receipt="receipt:<sha256>"`。使用原有 attachment 工具读取：

```python
attachment(ref="receipt:<sha256>", format="json")
```

`format="meta"` 返回大小等信息；json/text 返回原始完整 JSON，不再次精简。文件按内容寻址，0600 权限，并发写入使用完整临时文件后原子发布。引用只在配置该 receipt-dir 的 MCP 服务内解析。

只有归档成功后才返回简洁版本。归档失败时返回完整执行结果并附简短提示，避免把已经执行的动作伪装成工具失败。原始图片仍由现有附件/录像系统保存；这里保存的是完整 JSON 回执。

DSH 的大结果截断、附件编辑提示、上下文压缩机制没有改动。显式读取很大的原始存档仍受 Harness 的输出限制约束；动作规则已经在第一次能力回执中完整返回，不依赖读取该存档。

## 验证范围

测试覆盖原生 MCP tools/list 与 tools/call、动态设备工具、schema/参数一致性、一次调用只执行一次、完整回执恢复、到位失败保留、首次查询完整规则与同回执引用、图片对象保持、并发归档及磁盘失败回退。此模式没有改变规划器或仿真控制，不代表已验证真实 rollout 成功率或 API 延迟。
