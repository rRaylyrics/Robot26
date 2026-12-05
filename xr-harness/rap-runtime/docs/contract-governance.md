# 契约目录、迁移报告和验证证据

对外仍为 Describe / Write / Read；本页新增的是本地目录规则、离线工具和可选的 Write 准入检查。
`rap-contracts` 不连接机器人、不执行报告中的命令、不下载报告，也不修改输入文件。

## 契约正文与目录

`PublicContract` 保存能力的版本 URI、正文摘要、模板、允许参数和套件引用。
`CapabilityInstance` 保存设备实例绑定。相同 URI 的正文必须相同；不同驱动不能用同一个 URI
隐藏单位、时序或完成条件差异。本文采用不可改写的正文 pin：即使只改正文说明，也需要新版本；
不会在旧 URI 下默默替换已有客户端固定的正文。

目录 JSON 的格式为 `rap-contract-catalogue/v1`，完整 schema 在
`rap/catalogue.py:ENTRY_SCHEMA`。包内目录 `rap/data/contracts/catalogue.json`
目前保存 camera RGB collection 的 v1/v2 **草案**，没有 active 公共标准。
未收录的 vendor 契约仍可使用；目录不是强制进入公共命名空间的许可表。

每条记录包含 contract 的 URI + digest、status、supersedes、proposal 和 proposer。
active/deprecated/retired 记录还必须提供：

- 独立于提案组织的评审人、评审记录和时间。
- units_frames、timing、failure、validation_scope 四维评审文字。
- 至少两个实现者，采用同一种独立性依据（driver/repository/team）且身份不同。
- 同一套件及套件摘要下的通过记录，每份同时包含正例与负例计数、报告位置与摘要。

这些检查验证**声明格式及其内部一致性**，不认证评审人的真实身份、不证明两家驱动实际独立、
不验证远端报告内容。发布者仍须核对原始测试报告和独立评审。不能把任意自填的两行记录当成正式升位。

`supersedes` 必须显式引用旧契约及其精确 pin；工具不从名字、schema 相似度推断替代关系。
禁止自替代、重复前驱、已知前驱 pin 冲突和循环。只有 active 后继进入迁移候选。

目录更新必须和已提交的上一版比较：不能删除或改写已有 pin、抹去替代边、跳过状态阶段、
缩短已宣布的宽限期。状态为 draft → active → deprecated → retired；retired 记录不可再修改。
退役需要理由、时间窗口和至少跨一个 minor 版本的发布标识，不能在截止时间前退役。
这里检查的是所声明的版本顺序，不认证发布记录是否真实存在。
服务加载 retired 契约会失败；deprecated 契约在迁移期仍可使用。

```bash
# 包内草案目录自检
rap-contracts check

# CI 必须保留上一版文件；不传 --previous 就没有历史比较
rap-contracts check --catalogue catalogue.json --previous previous-catalogue.json

# 同时核对保存的 Describe：正文、实例展开、绑定 pin、当前证据适用性
rap-contracts check --catalogue catalogue.json --description describe.json

# 服务启动时校验目录，之后才打开驱动
rap --adapter robodojo --contract-catalogue catalogue.json
```

dev14 的离线检查还会从完整 Describe 的能力与资源目录重新解析绑定图，与每项 binding 快照和 pin 对照。
传入未过滤的 Describe，不能省略依赖目标或资源目录。旧版本没有解析图的声明须用对应版本工具检查，
不能把缺少信息解释为 dev14 图校验通过。能力内部 pin 正确，但依赖目标或资源目录与其快照不符，也会拒绝。

Describe 的 `catalogue_entries` 只返回本服务使用且目录已收录的条目；空列表不表示能力不可用。
服务启动校验不自动读取 Git 历史，发布流水线必须显式执行带 `--previous` 的检查。

## 迁移只生成报告

```bash
rap-contracts plan \
  --catalogue catalogue.json \
  --description describe.json \
  --instance-id left --capability move_joints \
  --contract replacement-contract.json \
  --parameters replacement-parameters.json > migration-report.json
```

description 是 protobuf JSON 的 Description；每个 `--contract` 文件是一份完整 PublicContract，
可以重复传入。额外正文不是新的信任来源，仍必须匹配目录 pin。省略 --parameters 时使用旧参数，
不猜测新契约要求的缺失字段。报告始终 `applied=false`。

| status | 含义 |
|---|---|
| no_candidate | 没有显式评审且 active 的后继 |
| ambiguous | 存在多个后继，需要人工选择，不能自动挑一个 |
| missing_contract_body | 后继正文尚未提供 |
| parameters_required | 新参数校验未通过 |
| review_required | 有效 schema/语义/交互/套件存在差异，输出 JSON pointer 差异及四维待评审状态 |
| conformance_required | 有效声明一致，仍需对新绑定重新运行套件 |

profile/summary 的差异另列为 editorial_changes；其他有效声明有任何变化，都不自动断言语义等价。
候选保留设备/能力身份、当前路由和实现绑定，清除旧 evidence，重新计算 binding_digest，
verification 改为 untested。原输入和运行中能力不变。
套件未声明时 required_suite 为空，必须先补齐正式套件，不能据此宣布迁移通过。

退出码：check 成功为 0；解析、pin 或治理校验失败为 2；plan 成功输出待处理报告为 3。
所有 plan 都需要后续处理，退出码 3 不代表工具崩溃，也不代表可以自动部署候选。

## 证据适用性与 Write 准入

每次 Describe 都重算 `verification_status`，不会缓存上一次的“当前有效”。
这个字段排除在 binding_digest 之外：时间流逝不会改变绑定身份。

一份可评估的 Evidence 必须包含精确 binding digest、契约声明的 suite、passed/failed verdict、
带时区的 tested_at/valid_until、报告位置及 sha256 摘要。conditions 必须明确固定
identity、implementation、revision、parameters。修改这些条件即使没有改实例路由，也会使证据失效。
固件/标定等若需要参与判定，必须显式纳入绑定参数并由驱动更新；不会凭空推断物理条件未变化。
invalidated_by 只接受 binding 或上述可观察条件；未知触发条件不能假装已监测。

状态为 unverified/current/expired/invalidated/failed/invalid。
相同绑定和套件下，较新的失败或过期记录覆盖较早的通过记录；同一时刻相互冲突时采用更严格的结果。
空报告、缺失条件、无有效期限、未来测试时间、skipped verdict、未声明套件都不能成为 current。

`current` 仅表示**所声明报告在当前可观察条件下适用**，不认证报告作者，也不证明报告摘要对应的文件
确实可用或通过物理测试。dev12 的[相机读套件](conformance.md)支持明确配置的受信本地报告导入，
会检查实际文件摘要及固定用例；不会自动把任意远端验收报告注入 evidence。
没有声明/运行套件的能力保持 unverified。不要将此字段用作唯一的实体安全许可。

WriteTarget 可设置 `require_current_evidence=true`。服务在 accepted 和驱动执行前检查，
后续批次也检查；失败返回 FAILED_PRECONDITION。同一流内不能切换该要求。
默认 false 保留草案能力的显式使用。时间在一条已接受的长动作中途到期，不会自动急停；
动作停止仍由原生完成/取消/故障策略处理。

尚未完成的独立工作：真实报告认证、跨厂商动作一致性套件与独立实现复验、
跨服务资源 lease/fencing 及其故障测试。目录 schema 与抽象类不替代这些工作。
