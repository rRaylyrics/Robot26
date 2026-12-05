# MAP 能力缺口、复用与平台注册

跨机型能力参考和 `*` 推荐项见 [能力总表](../capabilities.md)，自动注册流程见 [SKILL.md](../../SKILL.md)。具体机型实现遵守共同契约并保留在自己的适配器目录；下文的公共目录发布规则不阻止普通机型接入或使用 vendor 契约。


本文的 MAP 指仓库对设备与能力声明的**发现和比对**，不是另一套协议或公共动作表。对外仍是 Describe / Write / Read；现有[完整 Map 目录](../map-catalog.md)是 Test Tool 的固定版本只读集合，不等于全球机器注册表。

## 1. 从真实声明发现，而不是从名称猜测

获取指定实例的新 Describe（仅 Describe，无 Write）：

```bash
python tools/describe_snapshot.py --address <RAP主机:端口> \
  --expected-runtime-id <预期实例> --output <新目录>/capture
python tools/inspect_declarations.py --address <RAP主机:端口>
python -m tools.inspect_declarations --address 127.0.0.1:50055
```

文件由 `describe_snapshot.py` 以 protobuf JSON、`preserving_proto_field_name=True` 完整保存，并带 SHA256 元数据。它不做 Read 健康预览、不执行 device discovery、不验证物理设备；输出不自动收集 calibration 私有正文/凭据。不要再用仅 devices/capabilities 的 inspect 视图替代完整 Describe，因为依赖与 resources 是 pin 判定的一部分。

**MAP 比较顺序：**
1. 意图：哪个操作者任务、哪类实际设备、实现位置和原生身份。
2. 完整语义：input/output/read_options 的 schema，单位、坐标系、时间、完成状态、错误/断流。
3. 声明绑定：contract URI+digest、参数与 implementation、dependency 和 resource。
4. 实证：验证 scope/套件、精确 binding、当前条件、有效期、正例与负例。

所有资源只在当前 service 内解析，静态 MAP 快照不能推出跨服务仲裁。链接目录快照使老设备实现可追溯，但不会实时探测“现在可用”。

## 2. 已有公共契约能复用吗？

以下逐条成立才考虑相同公共 URI：

- 主语/作用范围、物理量及原点/轴/工具参考系一致，方向/顺序/单位无损兼容；
- 采样与生效时序、输入超时/取消、完成判据/部分执行、失败/断流语义一致；
- 公共正文的 schema 与可选 parameters 可合法展开；不能把厂商特有单位放进未定义 parameters；
- 实际 dependency/resource/implementation 写清，binding_digest 随这一实例变化；
- suite 符合当前声明，正负例在自己的设备与配置层通过。

常见可复用但**不同绑定**的例子：多个实例同名 device 的 `state` 共享正文，关节数、camera 安装矩阵是实例参数；`draft/camera/rgb-collection/v2` 是多实例相机读取契约，RoboDojo 同 capture 的强同步仍用独立 profile。`arm.move_eef` 是公共 TCP policy，不代替原生关节矢量。十四维 EX001、七轴 EX002、Desktop 的 `steps` 不“取公共前缀”复用。

常见**不能复用**的例子：相同 `position` 名字却是归一化夹爪命令/rad/jaw width；同样 `end_pose` 却是 link6 neutral/TCP workcell；`return_home` 与关节全零或 reset；两路/三路 JPEG 时序不同却标同一次 capture。数值能装入 schema 不代表语义相同。

## 3. 实际静态检查（含红/绿）

```bash
rap-contracts check
# 默认 bundled catalogue 只有草案；不提供 --previous 就不检查历史。
rap-contracts check --description <新文件>/archive/describe.json
rap-contracts check --catalogue <候选catalogue>.json \
  --previous <上一已提交catalogue>.json
```

- OK 只代表结构、正文、依赖与资源图和 pin 一致、适用的本地 evidence 可评估，**不认证作者、套件执行或物理健康**。
- 失败退出 2，报告输入不被修改；保存失败原文，不移除多目标依赖来让检查变绿。
- 新实例的 expected semantics 可用 [preflight](preflight-examples.md)，而 `rap-contracts` 才是 pin/目录检查工具；两者目的不同。

离线 `Mock` 的完整小例可先在本地建立服务验证这条 chain，指令见[部署预检](deploy-existing.md#2-用提交的代码和实际-cli-建立预检)。`Mock` describe 成功只测三 RPC 与模型，不是桌面、X2Real 或未来平台的注册证明。

完整 Map 如需重新打包遵循 [map-catalog 重建](../map-catalog.md)，使用已固定版本真实保存的 v3 Describe。其设备展示不提供写入，v2 的历史声明不自动转成 v3。不得用 Mock 或篡改 schema 冒充新部署。

## 4. 厂商扩展 → 公共升位

先实现实际能力，保留明确 `rap://<provider>/.../v<n>` 的 vendor profile；不要因为“未来可能统一”直接抢公共/active 名。厂商契约不按另一台设备的型号复制，provider 应具有稳定来源责任。

### 在现有版本规划中归集

适配器新增 vendor 能力时，在接入记录附上用途、缺失的公共契约、原生定义、真实 Describe、
验证证据和待比较的同类实现。日常经由 vendor URI 即可交付。按发布迭代集中复盘这些记录：

1. 按应用意图、设备种类和读写方向聚类，比较实际使用的字段、内在差异及允许保留的可选扩展。
2. 提炼已被多个实现验证的最小公共语义，优先复用已有公共契约；有足够共性但无可复用契约时立 draft。
   能力正文描述应用可依赖的共同保证；仿真/真机的原生实现、标定、限制和证据仍由各适配器维护。
3. 用真机与仿真共有的应用用例验证可替换性，并分别记录环境专有功能的负例。
   共同测试也要记录驱动和实现独立性，才能按下文门槛申请 active。
4. 升位后发布公共能力；仍有调用者的 vendor 能力按版本和迁移计划保留。
   公共契约无法覆盖的语义继续使用 vendor 扩展，并在后续迭代复盘。

### 缺口提案 / draft 的最低内容

草稿写明：用户/agent 目的、方向/access 与 interaction、完整 schema、版本来源、公开参数、实现路径、可替换关系的明确提议、四维语义与验证范围。四维固定为：`units_frames`、`timing`、`failure`、`validation_scope`。失败与超时必须独立讲清，成功响应的存根不能作为证据。

模板见[契约提案模板](contract-proposal-template.md)。每个新契约要有独立审查版，不要覆盖另一个已声明 URI 的正文。目录 schema 在 `rap/catalogue.py:ENTRY_SCHEMA`，真实 JSON 实例可从 `rap/data/contracts/catalogue.json` 和 `rap/tests/test_catalogue.py` 对照；不是参考库的 `map/catalogue.json`。

### active 的实际门槛

1. 两个**独立**实现者（各自 driver/repository/team 身份明确），报告采用同一种 independence 条件且在该条件下身份不同；不同包装、重复实例、同一转换代码或共享 driver 不算两份。原始证据和人工判断仍不可省略。
2. 双方通过同一 URI 和 digest 的 conformance suite，有正例、负例、报告 artifact+sha256+tested_at+passed。没有适用的套件就是尚缺 suite，不能伪造 positive_cases。当前真正提供的[相机读取套件](../conformance.md)范围严格，不是全平台能力 suite。
3. 非提案方组织/人审核四维语义和套件覆盖；不是另一个语言模型或团队标签就自动独立。工具检查 JSON 结构和日期关系，人工仍须核验作者、实现独立性及原始报告。
4. 目录包含精确 contract `{uri,digest}`、status、「用途/proposal/proposer」以及 active 要求的 review、implementers、supersedes。每条 contract URI/digest 在本仓库是不可改写身份；修订正文选择新 URI/version，见下面版本规则。
5. `draft → active → deprecated → retired`。保留前版记录与 supersedes、pins，不删除前版来规避历史。新服务不装载 retired；废弃必须有 grace period 与后续 release，详见[契约治理](../contract-governance.md)。

开发文件“晋升标准”和当前默认草案目录都不能被标为已经共识。设备能与公共 URI 启动，不等于 active 公共发布通过。

这些门槛只针对公共 `catalogue` 的 active 发布/升位，不是运行许可门：厂商 profile 可按实际能力实现、部署和使用，未升位不等于无效；日常已授权开发、测试也不因未升位而被阻塞。不新增没有工具支撑的额外审批步骤，也不将其他项目的流程、版本号或某次实验的 phase gate 当成本仓日常运行要求。

## 5. 版本、schema、binding 和 evidence 的关系

| 层次 | 回答 | 改动后的要求 |
|---|---|---|
| Wire / protocol_version | 三个 RPC 与 protobuf 兼容要求，当前 `3` | 协议评审与同步升级；隐藏 field 兼容不能代替声明支持检查 |
| PublicContract URI + digest | 共享能力的语义与正文 pinned 身份 | 本仓库不可在原 pin 下改正文；新版本重审、显式历史关系 |
| JSON schema + parameters_schema | 调用输入/输出及允许实例参数 | 不要拿来隐式换算单位/降级语义；字段名像不等同语义 |
| CapabilityInstance + binding_digest | 某台实际设备的定义、parameters、dependencies/resources/implementation | 任何条件变动重新导出、suite/evidence 重新关联；Write transcript 不自动继承 |
| Evidence + verification_status | 特定 suite 对对应 binding 的报告是否适用/过期/失败 | newer failed/expired 覆盖旧的 passed；不可改过去失败文件；套件外问题仍开放 |

URI 里的主版本一般用来表示**破坏性语义**；本仓库更严格的正文 pin 规则是哪怕文案修改，也用新版正文 identity，而不是默默替换原 URI/digest。可选字段放宽也需要新版和兼容性审查；不要套用参考库“只升 hash”的规则。

`supersedes` 由**发布评审**声明实际替代关系，不能由工具/Agent 按名字相似猜。迁移会从实例清除旧 evidence，candidate `verification=untested`，`applied=false`；不代表服务端已升版，不代表能出产动作授权。

```bash
rap-contracts plan --catalogue <catalogue>.json \
  --description <新文件>/archive/describe.json \
  --instance-id <实际设备ID> --capability <实际能力名> \
  --contract <候选完整PublicContract.json> \
  --parameters <显式新参数.json> > <新文件>/migration-report.json
```

- plan 成功产生报告退出 **3（待处理）**，不是失败，也不是部署完成。没有 `--parameters` 时保留旧参数，不自动补新必填字段。`--contract` 可重复。
- 处理所有状态：missing_contract_body、parameters_required、ambiguous、review_required、conformance_required、no_candidate。Old/new 原文与报告不修改。
- 人工逐项看 editorial 与实际语义差异、迁移预期与实际参数；通过后更新绑定/版本，写代码测试，重新获得证据。忠实保留旧厂商契约、评审和失败。绝不能从另一台机型猜关节数、夹爪单位或 home。
- 同 URI 找不到 candidate 并不阻塞私有契约继续使用；不升位不是错误，但也不会自动获得公共套件背书。

## 6. 平台注册是发布结论，不是另一个 RPC

本仓 RAP CLI 支持启动服务、发现三 RPC 能力和可选 Test Tool HTTP。它没有将 provider/机型自行导入平台的 register adapter 或 observation-endpoint 生成器；静态 build_map_catalog 也不是 registration。因此针对用户遇到的 `adapter discovery failed` 或 `platform observation endpoint not configured`，应该：

1. 保存调用方配置摘要、endpoint 必填项和错误，不向日志复制 token。
2. 把 **RAP gRPC、媒体、厂商 motion、platform observation** 四种地址分别记录（协议、主机/端口、provided by、health), 互相替代无效。
3. 用 `describe_snapshot` 验证预期实例并检查三 RPC，再运行适配器规定的只读阅读能力采集。
4. 向平台提交经过脱敏的 connection facts、非秘密 config、Describe digest、verification 和限制。平台发现 provider 具体字段由该外部平台提供；缺失就不能宣称“注册完成”。
5. 平台 HTTP 生成卡片/加载卡失败时，不能只调机器人来排除；需要 **platform HTTP handler log → provider adapter discovery → actual observation config → read probe → platform card reload** 的相互证据。

开放本地只读端口给平台同样属于网络变更，需要可信网络和负责人批准；RAP 自身没有 TLS/auth。别将未知 gRPC/debug 端口直接暴露成公网观察 endpoint。

## 7. 证据规则（失败不能隐藏）

每次验证记录 commit、实际带入参数、环境非秘密配置摘要、native revision、命令开始/结束、stdout/stderr 引用与报告文件、执行者/会话、成功和失败。设备可换时，包含 expected endpoint、runtime identity、未运行者，并把原生站点的私密日志留在指定私有目录；公开报告只保留必要摘要。

- 遇到失败就记录 failed 和具体指标/exception，不重新写 pass report，不用缺少的 capability 凭空补 green。
- 旧报告有效且 binding 如初只在明示条件下可用；新 commit/标定/依赖/控制器/媒体配置改变，重新验证。物理 health 与 verification applicability 是不同轴。
- `require_current_evidence` 可以是 Write 的额外 gate，但只约束已声明的具体 report。它不能替代跨进程 lease、现场安全控制或人工授权。
- 旧实验记录保留其固定对象和原始结果；新实例或新提交记录本次来源与验收范围。若沿用某个明确实验方案，才按该方案的报告/冻结规则维护，不能用旧报告覆盖新失败。
