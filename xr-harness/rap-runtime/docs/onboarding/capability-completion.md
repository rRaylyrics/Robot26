# RAP MAP 能力补齐规范

> 本文描述从发现能力缺口到公共契约升位的完整流程。如果你只需要使用已有的公共契约，直接查看 [capability-governance.md](capability-governance.md)；本文针对**主动补齐能力**的开发者。

## 适配边界

硬件端声明已经实现、具有真实原生依据的能力；应用按当前契约协商可接受的使用方式。缺能力不要求伪造兜底：组合两臂必须确有两台/两臂及显式映射，夹爪关节转换必须有真实关节/单位/控制模式，回位必须有来源和到位条件。关节全零不能替代 home，reset 也不是回位。

以当前 Describe 和 [能力参考](../capabilities.md)判断需要补什么，不按机型名字猜 WHEP/MJPEG、动作空间或硬件数量。语义不全时明确拒绝或保留缺项；共同契约相符才能复用。平台的模型和 UI 适配由平台维护，不在 RAP 重复实现。

## 1. 什么是 MAP 能力补齐

MAP（Machine Ability Profile）是 RAP 对设备与能力声明的发现和比对机制。能力补齐 = 发现某个能力在公共目录中缺失或不完整，然后通过规范流程将其补充为可复用的公共契约。

**核心原则**：
- 先证据后宣称
- 空壳不能通过
- 迁移不自动执行
- 厂商扩展与公共契约可共存

## 2. 发现能力缺口

### 2.1 从实际声明发现

```bash
# 获取指定实例的新 Describe（仅 Describe，无 Write）
python tools/describe_snapshot.py --address <RAP主机:端口> \
  --expected-runtime-id <预期实例> --output <新目录>/capture

# 查看声明摘要
python tools/inspect_declarations.py --address <RAP主机:端口>

# 查看 Mock 示例
python -m tools.inspect_declarations --address 127.0.0.1:50055
```

### 2.2 MAP 比较顺序

1. **意图**：哪个操作者任务、哪类实际设备、实现位置和原生身份
2. **完整语义**：input/output/read_options 的 schema，单位、坐标系、时间、完成状态、错误/断流
3. **声明绑定**：contract URI+digest、参数与 implementation、dependency 和 resource
4. **实证**：验证 scope/套件、精确 binding、当前条件、有效期、正例与负例

### 2.3 判断缺口类型

| 缺口类型 | 特征 | 处理方式 |
|---|---|---|
| **完全缺失** | 公共目录中没有对应能力 | 从厂商扩展开始，走完整升位流程 |
| **语义不匹配** | 有同名能力但单位/frame/时序不同 | 保留厂商契约，不偷换公共 URI |
| **参数差异** | 同一能力但实例参数不同 | 使用实例 parameters/binding，不需要新契约 |
| **验证缺失** | 有能力但缺少 conformance suite | 补充套件，走评审流程 |

## 3. 厂商扩展：第一步

### 3.1 创建厂商契约

新能力先在你的机型里用厂商扩展声明并实现：

```
rap://<你的provider>/<能力>/v1
```

契约体住在 `rap/adapters/<平台>/contracts/` 或对应机型的 contracts 目录。

### 3.2 厂商契约要求

- 保留真实单位、frame、时序、失效行为、资源、依赖与验证范围
- 不要因为"未来可能统一"直接抢公共/active 名
- provider 应具有稳定来源责任
- 契约不按另一台设备的型号复制

### 3.3 实现与验证

1. 在机型中实现该能力
2. 创建对应的 Binding
3. 运行只读验收
4. 运行写能力验收（如适用）
5. 保存证据

## 4. 公共升位流程

### 4.1 前置条件

升位到公共 `active` 需要同时满足：

| 条件 | 要求 |
|---|---|
| **独立实现者** | ≥2 个独立实现者（各自 driver/repository/team 身份明确） |
| **Conformance** | 双方通过同一 URI 和 digest 的 conformance suite，有正例、负例 |
| **语义评审** | 非提案方组织/人审核四维语义和套件覆盖 |
| **目录记录** | 目录包含精确 contract、status、review、implementers、supersedes |

**独立性定义**：独立维护、独立把原生语义映射到契约字段的代码路径——独立代码库/团队/驱动，三者居其一。同一驱动的透传组合、同一团队换包装、同一代码的两个 fork 都不算。

### 4.2 创建提案

草稿写明：
- 用户/agent 目的
- 方向/access 与 interaction
- 完整 schema
- 版本来源
- 公开参数
- 实现路径
- 可替换关系的明确提议
- 四维语义与验证范围

四维固定为：
1. `units_frames`：每个字段的单位、正负方向、坐标系、参考间距、有效范围
2. `timing`：采样/生效/完成的定义，频率或频率范围，最大允许数据年龄
3. `failure`：失败和断流如何处理，事件能否丢弃，缺失值的含义
4. `validation_scope`：验证到什么程度，没验证到什么（明说，不猜）

模板见 [契约提案模板](contract-proposal-template.md)。

### 4.3 Conformance Suite

套件须含**负路径测试**（错误码/失败语义至少一例），全 PASS 的正路径不构成"失效行为已验证"。

当前真正提供的套件：
- [相机读取套件](../conformance.md)：严格范围，不是全平台能力 suite

没有适用的套件就是尚缺 suite，不能伪造 positive_cases。

### 4.4 语义评审

- 评审人不是提出人（同事 ≠ 非提出方）
- 至少一名非提案方参与
- 审核四维语义和套件覆盖
- 不是另一个语言模型或团队标签就自动独立

### 4.5 目录更新

目录 schema 在 `rap/catalogue.py:ENTRY_SCHEMA`。每条 contract 包含：

```json
{
  "uri": "rap://<domain>/<capability>/v<n>",
  "digest": "<sha256>",
  "status": "active",
  "proposal": "<提案路径>",
  "proposer": "<提出方>",
  "review": {
    "reviewer": "<非提案方评审人>",
    "at": "<评审时间>"
  },
  "implementers": [
    {"identity": "<实现者1>", "evidence": "<证据路径>"},
    {"identity": "<实现者2>", "evidence": "<证据路径>"}
  ],
  "supersedes": []
}
```

## 5. 版本与兼容

### 5.1 版本规则

| 改动类型 | 版本影响 |
|---|---|
| 散文润色（不改语义） | 本仓库更严格：用新版正文 identity，不默默替换原 URI/digest |
| 加可选字段、放宽限制 | 次版本 + 兼容性审查 |
| 改语义、改单位、删字段、收紧限制 | 主版本 |

### 5.2 URI 与 digest

- 每条 contract URI/digest 在本仓库是不可改写身份
- 修订正文选择新 URI/version
- v1→v2 过渡期两版都可被声明
- catalogue 保留两版条目直至退役流程走完

### 5.3 supersedes

- 由**发布评审**声明实际替代关系
- 不能由工具/Agent 按名字相似猜
- 迁移会从实例清除旧 evidence，candidate `verification=untested`

## 6. 契约迁移

### 6.1 迁移检查

```bash
rap-contracts plan --catalogue <catalogue>.json \
  --description <新文件>/archive/describe.json \
  --instance-id <实际设备ID> --capability <实际能力名> \
  --contract <候选完整PublicContract.json> \
  --parameters <显式新参数.json> > <新文件>/migration-report.json
```

### 6.2 迁移状态处理

| 状态 | 含义 | 处理 |
|---|---|---|
| `missing_contract_body` | 找不到候选契约体 | 检查契约路径 |
| `parameters_required` | 需要新参数 | 提供 `--parameters` |
| `ambiguous` | 多个候选 | 人工选择 |
| `review_required` | 需要评审 | 组织语义评审 |
| `conformance_required` | 需要 conformance | 运行套件 |
| `no_candidate` | 无候选 | 继续使用厂商契约 |

### 6.3 迁移后

- 更新绑定/版本
- 写代码测试
- 重新获得证据
- 忠实保留旧厂商契约、评审和失败

## 7. 退役

### 7.1 退役规则

- 只有 `deprecate`，没有物理删除
- 退役条目必须带：理由、替代契约（如有）、宽限期
- 宽限期内 conformance 仍跑
- 期满后标 `retired`，声明侧即违规

### 7.2 禁止

- 为绕过评审把退役契约换个 URI 重新入库（视同未评审）

## 8. 常见错误

| 错误 | 正确做法 |
|---|---|
| 把只有自己机型用的能力直接塞进公共目录 | 需要 ≥2 独立实现者 + 评审 |
| 改一份已入库契约的语义而不升版本 | 改语义必须升主版本 |
| 复制契约文本做"小改动" | 契约引用不复制 |
| 为 9 个同类传感器生成 9 个公共定义 | 同型实例共享契约，参数区分 |
| 用 `rap-contracts plan` 自动批准迁移 | plan 只生成报告，永不自动批准 |
| 把厂商契约的 `supersedes` 由工具猜测 | 只能由评审后的显式映射 |

## 9. 工具速查

```bash
# 静态检查
rap-contracts check
rap-contracts check --description <archive>/describe.json
rap-contracts check --catalogue <候选>.json --previous <上一版>.json

# 迁移计划
rap-contracts plan --catalogue <catalogue>.json \
  --description <archive>/describe.json \
  --instance-id <设备ID> --capability <能力名> \
  --contract <候选.json> --parameters <参数.json>

# 相机 conformance
rap-conformance-camera --address ... --instance-id cam --capability rgb --output <报告>

# 声明归档
python tools/describe_snapshot.py --address <endpoint> --output <新目录>

# 静态预检
python tools/preflight_readonly.py --config <配置>.json \
  --describe <archive>/describe.json --output <报告>.json
```
