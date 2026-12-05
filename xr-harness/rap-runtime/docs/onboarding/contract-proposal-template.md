# RAP V3 契约提案（模板）

> 从本文件复制到**你的提案专属新文件**。先读[MAP 与平台注册](capability-governance.md)和[治理原文](../contract-governance.md)。此模板是审查材料，不是可直接启动的新公共契约文件、不是独立标准，更不是机器人准入。缺信息填 `unknown`；空缺不通过 active 发布。

## 1. 身份与状态

- URI：**新的精确 URI**，`rap://<provider>/<capability>/v<n>` 或经由审查的公共域。
- Digest：`unknown`；必须对照实际 `PublicContract` 正文，格式 `sha256:<64 hex>`；不能自填伪造。
- 状态：`draft / active / deprecated / retired`（新提案通常 `draft`）。
- Proposal artifact（路径/去密链接）：unknown。
- Proposer `{id, organization}`：unknown；不要虚构独立团队。
- 原始实现者/adapter/机型/真实原生 scope：unknown。
- 需要替代的旧 PublicContract `{uri,digest}`：unknown；升位评审明确记录 `supersedes`，工具不推断。

## 2. 目的与位置

- 服务操作者实际做什么：unknown。
- 支持 Agent 选择什么能力，如何发现及发现哪些缺口：unknown。
- Access：`read/write`；kind：`state/observation/action/service/stream`（按业务语义，不决定 RPC 方向）。
- 使用的原生设备与 endpoint/Binding 路径：unknown；driver 细节不进共享 Runtime。
- 对应 suite URI + digest、manifest 与负例：unknown；没有就明确“套件尚缺”。

## 3. 公共正文与参数

在此附 `PublicContract` 正文或去密链接：URI/digest、profile、summary、template（access/kind/input/output/read_options/semantics/options）、conformance_suite。无需复制 protobuf；不出现新 RPC 或特殊 transactional channel，Input/Target 按[实际协议](../protocol.md)。

这里只放模板内允许的 `$parameter` 实例替换与 `parameters_schema`。**不得声明：**
- 用 parameters 塞未评审的单位、frame、控制时序或错误语义；
- 根据其它设备猜 joint_count、gripper unit 或 endpoint；
- 把需要第二种实现的公共 API 当作 vendor 参数即可全平台兼容；
- 把硬件实际资源或 secret control token 放进契约。

## 4. 四项语义评审（所有值核对实现）

### `units_frames`

- 每一物理量的单位、正负方向、有效范围、限值和原生转换点：unknown。
- 位姿原点物理点、已包含的 home/base/tool 偏移算式、XYZW/WXYZ、matrix row/column：unknown。
- TCP/link/joint/camera 光学/工作任务的 frame 身份和转换来源，静态与动态多样本时间对齐：unknown。
- command gripper 的 closed/open、中途 interpolation、反馈 physical jaw width/drive/rad/effort 各自定义：unknown。
- zero、home、return-home、environment reset、episode initial pose 是否分别存在及定义：unknown。

### `timing`

- Sample stamp 是 measured、received、host、computed、simulated 还是 step-validated：unknown。
- 命令何时装载、实际下发、完成，序列周期/超时/允许迟到值：unknown。
- required native ticks/duration、max digest freshness、multi-target skew 与实际同步保证：unknown。
- done_writing、取消/drain/finish、断连及 cleanup failure 的可见状态：unknown。

### `failure`

- 不完整/未知 schema, out of limits, unavailable device, partial execution 的错误：unknown。
- 命令未知已执行时 request replay/查询规则，禁止盲目重试：unknown。
- Stop/reset/home 的作用和未涵盖资源，软件 stop 不等于硬急停：unknown。
- 二进制 max block、encoding、断流 drain/cancel 生命周期：unknown。
- **负例**及必须观察到的 gRPC/operation error：unknown。

### `validation_scope`

- 已测：哪个物理/仿真/替代设备、identity、revision、parameter、scope：unknown。
- 未测：真机/仿真/图像同步/外参/碰撞/任务完成/浏览器媒体解码等：unknown。
- 测试前提：gpu owner/许可/现场资源/源 revision/suite hash：unknown。
- 有效期/invalidated_by 可观察 drift：unknown，不能声称永远有效。

## 5. 实现与证据（不是“打算实现”）

| 独立实现 | independence kind/id | suite URI+digest | artifact+SHA256 | positive/negative | tested_at | verdict |
|---|---|---|---|---:|---|
| unknown | unknown | unknown | unknown | unknown | unknown | unknown |
| unknown | unknown | unknown | unknown | unknown | unknown | unknown |

当前 default bundled 目录只承载草案。`active` 至少需要两个按同一独立条件区分清楚的实现、共同 pinned suite 的各自正负证据与非提案组织四维审核。按机型复制同一 driver 或同一团队换 API 名称不能自行宣称满足独立性。

## 6. 独立评审与目录条目

- Reviewer id/organization/at/artifact，独立于 proposer：unknown。
- Accepted units_frames / timing / failure / validation_scope 逐项原文：unknown。
- Provenance/原报告审查与原始 SHA 已由谁核对：unknown。

候选目录形状严格见 `rap/catalogue.py:ENTRY_SCHEMA`：通用字段 `contract/status/supersedes/proposal/proposer`；发布级字段 `review/implementers`；退役需 `retirement`。以现仓单位、report schema 为准，不能拿参考库的 map catalog 字段直接写本目录。

```bash
rap-contracts check --catalogue <candidate-catalogue.json> \
  --previous <previous-committed-catalogue.json>
```

## 7. 升位后的处理

运行 `rap-contracts plan`，提供真实完整 Describe、候选 contract 及明确新 parameters。保存 nonmutating report 与退出码，处理所有差异、标定、依赖和 evidence。迁移后重新运行目标机型自己的实际 suite；**新 binding 自动 untested**，不得复用别台设备验收。原 vendor 契约、旧 version、失败和原日志不删除。
