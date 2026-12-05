# 统一扩展 registry / profile（第一批）

本批建立统一基座，已有生产消费者的 **10 个业务面 / 11 个 kind** 全部接入：

| kind | 业务面 | 真实消费者 | 协议 | 状态 |
|---|---|---|---|---|
| `telemetry` | telemetry | `plugins` 的 `plugin.yaml` 生命周期 | `plugin-manifest-v1` | 已接线 |
| `shadow-watcher` | Watcher（含 shadow） | `shadow_watchers` 的有界子进程 worker | `stdin-json-v1` | 已接线 |
| `watcher` | Watcher（含 shadow） | `platform/launch/providers` 的判定 argv | `launch-provider-v1` | 已接线 |
| `monitor` | Monitor | `platform/launch/providers` 的监视 argv | `launch-provider-v1` | 已接线 |
| `action` | Action | `domains.action_ops` 的 direct preview/confirm 与预算执行 | `action-policy-v1` | 已接线 |
| `teleop` | 遥操 | `client.runtime._teleop_start` 的 RAP 映射 | `teleop-mapping-v1` | 已接线 |
| `mcp-toolset` | MCP | `platform/mcp_toolsets.py` 只读 provider；内置 sample + `plugins/mcp_toolsets/_contrib` 静态贡献（HTTP/stdio `/mcp`） | `mcp-toolset-v1` | 已接线 |
| `panel` | panel | 前端可信 Vue 面板（`GET /api/v1/extensions` 驱动开关） | `panel-manifest-v1` | 已接线 |
| `human-input` | 人判 | 既有 operator 手柄边沿 → `_human_button_action` → 真实判定入口的按通道映射 | `human-input-map-v1` | 已接线 |
| `vla` | VLA | `data_sources.vla_registry` 的合并读路径 | `vla-registry-v1` | 已接线 |
| `rap` | RAP | `data_sources.system0_registry.Registry` 的连接视图 | `rap-connection-v1` | 已接线 |

所有 11 个 kind 都有真实消费者；不再用 “reserved but not wired” 描述任何已接 kind。

### 默认与明确关闭

- 未设置 `CEREBELLUM_EXTENSION_PROFILE`：保留历史默认。telemetry/shadow 走旧
  manifest/profile 选择，panel 走随包清单的 `enabled`，watcher/monitor 走内置
  `BUILTIN_PROVIDER_CATALOG`，action/teleop 走内置恒等策略，VLA/RAP 不加载任何
  provider 行。普通用户手工维护的 `vla_backends.json` / `system0-connections.json`
  行为不变。
- 设置统一 profile：它是所有 wired kind 的唯一选择源。省略某个 kind = 该 kind 未
  配置：watcher/monitor/action/teleop 仍用内置实现，VLA/RAP 仍不加载 provider 行；
  telemetry/shadow/MCP 工具集/面板则不运行、不加载（等同全关，不回退旧
  manifest/profile/随包清单默认）。显式 `enabled:false` = 该 kind 明确关闭，
  不回落；未知 id、重复条目、坏协议/版本、非法字段、候选冲突 = 该 kind fail
  closed，不回落，并在 inventory `diagnostics` 中脱敏公开。
- 只有既有的 `POST /system0`（activate）能改写 RAP provider selection marker；
  普通文件编辑、重启或 extension refresh 都不能把失效选择自动换成另一台设备。

### 磁盘声明 / 可信代码分界

- `watcher`/`monitor`：`plugins/launch_providers/*.json` 是只数据声明，host 仍拥有
  argv、准入、文件、env、权限、起停、回收与 stop/judge/confirm 安全字段。
- `action`/`teleop`：候选只来自随包可信 `plugins.motion_providers` 白名单；profile
  只写 kind/id，没有 module/entry/argv/params/callable 字段。provider 只拿纯数据，
  拿不到机械臂句柄、网关凭据、会话或 RPC 客户端；host 保留校验、预览票据、租约、
  幂等、停机、broker 与执行权威。
- `mcp-toolset`：`plugins/mcp_toolsets/<id>/manifest.json` 只按 id 指向已安装的
  只读描述符，不能声明 module/path/entry/code、设备或写引用。描述符来源只有两处：
  `platform/mcp_toolsets.py` 的内置 `sample.readonly`（保证未装 plugins 的历史镜像
  行为），以及随包目录 `plugins/mcp_toolsets/_contrib/` 的**显式 Python allowlist**
  （`LOADERS` 中每个固定 loader 函数内部做一次固定 import；新增实现只改插件包和该
  名单，不改 platform 业务；单个贡献 import 失败只报脱敏类别，不影响其它贡献）。宿主
  仍拥有 registry、命名、JSON Schema、并发/超时、诊断与失败隔离。
- `human-input`：`plugins/human_inputs/*.json` 只是 alias map，只经 host 固定
  `operator_input` 通道进入既有判定边沿；HTTP/WS/MCP 调用方不能自带 channel/source。
- `vla`/`rap`：`plugins/device_providers/*.json` 只含 endpoint/label/transport/
  connection 等既有字段；VLA/System0 consumer 仍执行 endpoint、凭据、Describe 与
  write 校验，provider 行只在内存，不写入用户持久 JSON。
- `telemetry`/`panel`/`shadow-watcher`：来自磁盘上的随包 manifest/可信代码目录；
  profile 只选择已安装项，不安装、不下载、不执行 profile 指定的新代码。
- 这些目录是 discovery 的**薄入口**，不是第二套 loader，也不是权限沙箱。新增实现
  仍需随包发布并由 host 审查；不存在“随意热装任意 provider”的路径。

### 启动与清理

`client.runtime` 在 import 期、`System0Registry` 创建之前构建一次统一 registry，并把
同一个对象注入 VLA 与 System0；MCP、launch、telemetry、shadow、watcher/monitor 也
只读这一份快照。设备选择在进程 boot 时冻结：后续 extension refresh 只影响
telemetry/shadow/MCP 的装配/盘点，不会热替换 VLA/System0 provider 视图；改 profile、
manifest、endpoint 或 `env_override` 需重启。`stop_background_services` 清理
telemetry/shadow/MCP 运行态并丢弃可重建 registry；重启时设备 provider 视图仍取 boot
选择并重新水合 inventory。目录/入口本身不启动线程，host 负责生命周期与清理。

`vla`/`rap` 候选来自 `plugins/device_providers/*.json`（只读声明式 JSON），由同一个
`ExtensionCandidateCatalog` 校验。VLA 合并缓存按注册表文件 mtime/size 与启动 registry
身份命中；不再把 provider 行纳入字典序默认回退，只有文件 `default` 或 `VLA_BACKEND`
显式指名 provider 时才采用。凭据仍走 `data_sources.vla_secrets`（`vla_secrets.json`，
0600）或容器级 `VLA_API_KEY`；manifest 不落凭据。同 id 冲突由用户行胜出，并在
`GET /api/v1/extensions` 的脱敏 `provider_diagnostics`/`diagnostics` 中公开。

仓库本身**不随包任何 device manifest**：`cerebellum/plugins/device_providers/` 允许
不存在或为空，空目录/无清单是合法默认，表示没有 provider 行，不影响普通用户 JSON。
现代镜像只复制 `plugins/device_providers.py` parser，不伪造空目录；部署时由配置管理
或只读卷把自建 `*.json` 放到该目录（或测试注入 `device_root`），重启后由 boot registry
读取。provider manifest 不得写入用户持久 `vla_backends.json` /
`system0-connections.json`，也不得携带凭据。

`rap` 被显式激活时，`system0.json` 额外写入非秘密
`provider: {source, id, fingerprint}`（身份 + motion endpoint 指纹）。若下次启动该
provider 被删除/禁用、profile 损坏、同 id 被普通持久行覆盖或 endpoint 变化，host 保持
原选中 id 并构造不可执行 placeholder，`/system0` 读接口暴露 `selection_error`；`/run`、
直驱动作/推理 RPC、遥操作在入口一律 409/失败关闭，绝不回退到 `CEREBELLUM_MOTION_ADDR`
或 env 默认设备。只有既有的 `POST /system0`（activate）显式重选并成功落盘后，才清除
fault 并重写/删除 marker。没有 marker 的旧用户 `system0.json` 仍按原逻辑处理。

`watcher`/`monitor` 的内置候选直接镜像
`launch.providers.BUILTIN_PROVIDER_CATALOG`（id 与 `/run` 的 `watcher_scheme` /
`monitor` 值一致）。注册表只做**选择**；host 仍负责准入、锁、哨兵、文件、env、权限、
起停与回收，`_build_watcher_command` / `_build_monitor_command` 仍由 host 调用。没有
统一 profile 时，这两类仍走内置表（未配置即内置）；一旦 profile 配置了该 kind：
显式 `enabled:false` 或重复/冲突/未知条目都 fail closed，绝不默默回落到内置实现。

### 生产包（`plugins/launch_providers/`）

`build_registry()` 默认 discovery 会读取
`plugins/launch_providers/manifests/*.json`。清单是**只数据**的
`DelegatedProvider` 声明（`kind/id/version/protocol/base/overrides`），不能声明
entry/callable/argv/path/env/secret。`overrides` 与进程内可信委派共享同一 allowlist
和范围校验：watcher 只可调判定节奏，monitor 只可调监视节奏/展示参数；`enforce_stop`、
motion/home 判定、判定状态圈选、确认阈值、模式与设备绑定始终取宿主 run context，
清单中出现即拒绝并产生不含声明值的安全脱敏诊断。未知键或越界值同样让该包整体失效。

示例包（`quiet_link`、`strict_rules`、`wide_monitor`）始终以 `enabled:false` 进入
盘点，只有统一 profile 选中才生效；默认 watcher/monitor 仍是同一份
`BUILTIN_PROVIDER_CATALOG`。`profiles/example.json` 是一个可直接使用的固定例子：

```bash
CEREBELLUM_EXTENSION_PROFILE=plugins/launch_providers/profiles/example.json ...
```

`/run` 的 wire（`watcher_scheme=link`、`monitor=mid_term`）不变，host 在默认
discovery 的真实清单里解析到委派变体后仍调用内置 builder。详见
[`launch_providers/README.md`](launch_providers/README.md)。

## Action / 遥操 motion providers

`action`/`teleop` 走同一张 registry/profile，不再有第二个 loader。候选来自随包
可信白名单 `plugins.motion_providers.TRUSTED_PROVIDER_CATALOG`；profile **只能写
`kind` + `id`**，没有 `module`/`entry`/`argv`/`params`/callable 字段，因此不会
import 或执行任何 profile 指定的外部代码。provider 只拿纯数据（请求视图 / RAP
mapping 副本），拿不到机械臂句柄、网关凭据、会话或 RPC 客户端；宿主仍负责所有
校验、确认、租约、停机、幂等、`Teleoperation` 创建和 broker 所有权。

随包示例：

| kind | id | 行为 |
|---|---|---|
| `action` | `action.builtin` | 默认恒等策略（历史行为） |
| `action` | `action.bounded-dt` | 只收紧：`control_dt_s` 不低于 0.05，`max_steps` 不超过 64；不改写 chunks |
| `teleop` | `teleop.builtin` | 默认无操作适配器（历史行为） |
| `teleop` | `teleop.gripper-safe` | 只关掉额外夹爪映射并把夹爪量程收窄到 [0.2, 0.8]；地址/臂/guiding/节拍不可改 |

可直接使用的完整 profile 示例：
`plugins/profiles/motion-providers.json`（相对 `cerebellum/`）：

```json
{
  "schema": 1,
  "extensions": [
    {"kind": "action", "id": "action.bounded-dt",
     "protocol": "action-policy-v1", "version": "1"},
    {"kind": "teleop", "id": "teleop.gripper-safe",
     "protocol": "teleop-mapping-v1", "version": "1"}
  ]
}
```

选择语义（与 watcher/monitor 一致）：

- 统一 profile 完全省略 `action`/`teleop`：该 kind 未配置，仍用 builtin；
- 选中一个可信 id：该 kind 用该 provider；
- 显式 `enabled:false`、重复/冲突、未知 id、错误协议/版本、非法/额外键、
  candidate source 冲突：该 kind 被 blocked/refused，绝不回落 builtin；
- 同一 kind 出现多个启用候选且没有唯一选择：拒绝，绝不 last-write-wins；
- 无统一 profile 的旧部署：只注册 builtin，wire/调用形状不变。

`action` 的 direct 与预算（`motion_run(mode="action")`）preview→confirm 都有额外
绑定：显式策略预览会写一张短期票据（内存 + 原有幂等 SQLite 旁表）；首次 confirm
必须命中同一请求摘要、有效载荷/策略指纹和策略 id/version，票据在打开机器人写 RPC
前原子消费。provider 输出变化、策略版本变化、策略被禁用/移除、以及统一 app 重启
后策略消失，都会 409 拒绝，要求重新预览；默认 builtin 不需要票据。票据不新增
HTTP/MCP 字段，现有 UI/MCP 无需回传 token。幂等台账**文件明确不存在**时，旧
builtin 直发兼容路径才成立；台账已存在但读取/查询失败（SQLite/权限/挂载故障）
一律 503，不能用“删除 action kind + 存储故障”绕过重启前的显式策略票据。
全新默认部署不会为了预览而创建空台账。

## 可插拔候选源（下一批复用）

`build_registry(..., candidate_sources=(source,))` 接受任意实现下面协议的**进程内可信**
对象。通用候选源只做只读发现：不 import 插件代码、不启线程/worker、不碰设备、不发
网络请求。`mcp-toolset` 是受控例外：宿主只静态 import 随包 `_contrib/` 的显式
allowlist，清单本身仍不能指定模块/路径/代码。`ExtensionSpec` 自带 `kind/protocol`；
`target` 只留在注册表内部，不进盘点。

```python
class MyCandidateSource:
    name = "builtin:my-family"
    def candidates(self) -> Iterable[ExtensionSpec]:
        yield ExtensionSpec(
            kind="monitor", id="my_monitor", version="0.1.0",
            protocol="monitor-v1", enabled=True, source="manifest",
            target=internal_manifest,   # 永不出现在 inventory
        )
```

`ExtensionCandidateCatalog`（`plugins.extensions` 导出）负责校验、判重与优先级：
内置 telemetry/shadow/panel/watcher/monitor/mcp-toolset/human-input/vla/rap/
action/teleop 用优先级 100，外部源默认 0。对 launch、MCP-toolset、device 与 motion
kind，同 key 冲突、非法候选或坏 profile 一律把整个 kind 标成 blocked（fail closed），
不会“内置胜出后照常执行”；冲突与源异常都写 inventory `diagnostics`。一个源失败不会
藏住其它候选。诊断字符串用安全转换（坏的 `__str__`/`__bool__` 不会中断整轮盘点）并
脱敏绝对路径（包括可配置的 panel/manifest root）。新增 kind 仍须在 `WIRED_KINDS` /
`KIND_PROTOCOLS` 显式宣布生产接线；当前 11 个 kind 已全部接线，候选源不能绕过该表。

面板候选是这条路的首个实例：`plugins/panels/manifests/*.json` 是随包可信数据，
由 `_PanelCandidateSource` 收集；新增面板 = 后端加同 id 清单 + 前端
`web/src/panels/contributions/` 加可信 Vue contribution，`build_registry` 与
`App.vue` 都不用改。

### 可信委派变体（watcher/monitor）

新第三方脚本**不会**收到 `WatcherLaunchContext`/`MonitorLaunchContext`（其中含密钥、
哨兵路径、run 目录和设备地址），也没有任意 argv/callable 入口。可信变体包只返回一个
声明式 `DelegatedProvider(kind, id, base, overrides)`：`base` 必须是内置 runner。
`overrides` 只保留明确非写权限的调节范围：watcher 的判定节奏（`judge_interval_s`）和
monitor 的监视节奏/展示参数（`mid_term_s`、`long_term_midterms`、`monitor_params`）。
`enforce_stop`、`motion_judge_*`、`home_judge_*`、`watcher_states`、确认阈值、
`watcher_scheme`/`watcher_type` 与设备地址等 **host safety** 字段不接受覆盖：host 校验
后直接拒绝，并用不含声明值/路径的诊断让该包失效，final argv 始终使用本 run 的
context。路径、文件、env、密钥、设备地址、权限与进程生命周期同样不可覆盖。

```python
from launch.providers.variants import DelegatedProvider

class VariantSource:
    name = "trusted:variants"
    diagnostics = ()
    def candidates(self):
        return [
            ExtensionSpec(
                kind="watcher", id="quiet_link", version="1",
                protocol="launch-provider-v1", enabled=True, source="variant",
                target=DelegatedProvider(
                    kind="watcher", id="quiet_link", base="link",
                    overrides={"judge_interval_s": 2.5})),
            ExtensionSpec(
                kind="monitor", id="wide_monitor", version="1",
                protocol="launch-provider-v1", enabled=True, source="variant",
                target=DelegatedProvider(
                    kind="monitor", id="wide_monitor", base="mid_term",
                    overrides={"monitor_params": {
                        "interval_s": 20, "layout": "panels"}})),
        ]
```

profile 选中 `watcher/quiet_link` / `monitor/wide_monitor` 后，`/run` 仍用原来的
`watcher_scheme=link`、`monitor=mid_term`；host 查找时允许“唯一一个委派到该 base 的
变体”代替内置实现，因此不需要改 `/run` JSON 或宿主分支。若同一 base 有多个启用变体，
或既有内置条目又有委派变体，视为不明确并 fail closed。

## human-input（既有实体输入通道的可替换适配器，可选）

`human-input` 不是通用第三方网络通道，也不在 HTTP/WS/MCP 判定入口上做归一化。它是
**既有 operator 手柄/RAP 边沿输入通道**的可替换映射：`RapOperatorInputClient` 与旧
`AdapterInputClient` 已经产生受宿主控制的按下沿，宿主在
`domains/input_buttons._handle_adapter_input` 里把右柄（judgment）的原始键名解析为
既有人工判定枚举，再交给原有 `_human_button_action` → `_verdict_payload` /
`_human_assist_payload`。包只影响这一条宿主-owned 通道。

可信包在 `cerebellum/plugins/human_inputs/<id>/manifest.json` 放声明式 JSON
（不 import Python）：

```json
{
  "schema": 1,
  "kind": "human-input",
  "id": "operator_sw4",
  "version": "1.0.0",
  "protocol": "human-input-map-v1",
  "aliases": {"sw4": "complete"}
}
```

- 只允许 `aliases`：最多 64 项，键大小写不敏感，值必须是人判枚举
  `complete/error/failure/mistake` 之一；`failure` 在解析期归一为 `error`，因此
  `/verdict` 与 `/human-assist` 语义一致。`correction/cancel/hold/stop/takeover/...`
  不是别名目标；新通道不能借别名表获得纠偏、取消、停机或动作能力。
- `complete/error/failure/mistake/correction/cancel` 是宿主保留词，任何包都不得重映射；
  即使 fake/异常 registry 给出恶意表，宿主也先认这些 canonical 值。
- 不允许 `task/actor/source/step/force/authorization/reason`、动作、停机或重复校验字段；
  未知键、非判定目标（如 `stop`/`takeover`/`run`）、重复别名会让整个包失效并产生诊断。
- **通道由 profile 绑定，包不能自报**：profile 条目可带 `"channel":
  "operator_input"`，这是本批唯一允许的真实受控通道。没有 `channel` 的选中包保持惰性
  （启动诊断 `no channel binding`）；未知通道直接拒绝。`source`/`channel` 写在 HTTP、
  WS 或 MCP 请求体里没有任何作用。
- 同一按下沿最多产生一个判定动作：canonical 物理键（SW1/SW2/SW3、接管键）优先；
  只有未被 canonical bindings 占用的原始键才查别名，两个别名指向同一目标也只发一次。
- 归一化后仍走原有的 active task、watcher_type、启用判定状态、理由、步戳、重复确认与
  状态机门。来源仍由宿主传入，包不能修改；理由、步号、force 也不会由包提供。
- 未选中任何 `human-input`、或选中但未绑定通道时，物理/网页/控制面行为与之前完全一致。
- 多选时同通道同别名映射到不同目标：启动诊断可见；冲突只废掉该别名，其他别名与
  canonical 输入继续工作，不会整条通道 400。

stable contribution API（供独立开发的通用 catalog 调用）：

```python
from plugins.human_inputs import (
    HUMAN_INPUT_PROTOCOL, REAL_INPUT_CHANNELS, aliases_for_channel, candidates,
)
specs, errors = candidates()   # ExtensionSpec(kind="human-input", target=HumanInputTarget)
aliases, conflicts = aliases_for_channel(registry, channel="operator_input")
```

profile 示例（`CEREBELLUM_EXTENSION_PROFILE` 可直接内联或指向文件）：

```json
{
  "schema": 1,
  "extensions": [
    {
      "kind": "human-input",
      "id": "operator_sw4",
      "version": "1.0.0",
      "channel": "operator_input"
    }
  ]
}
```

仓库内可直接用
`CEREBELLUM_EXTENSION_PROFILE=plugins/human_inputs/profiles/example.json` 选择真实示例
`operator_sw4`（右柄 SW4 → complete）；不设置时默认仍只激活遥测/旧影子配置。`sw4`
是 `RapOperatorInputClient` 实际发布的按钮位（legacy Adapter 事件也可带同名字段），
不是示例占位词。

> 注意：`CEREBELLUM_EXTENSION_PROFILE` 一旦设置就是所有已接线 kind 的唯一选择源，
> **不会回退**到默认遥测注册。上面的最小示例只演示 `human-input` 绑定；生产部署若仍需
> 既有遥测，必须把对应 `telemetry` 条目一并写进同一个 profile，否则遥测不会被注册
> （盘点里可见为空，但没有额外报错）。条目带 `version` 时会与安装包精确比对，仓库示例
> 已钉 `operator_sw4@1.0.0`。

## Profile

`CEREBELLUM_EXTENSION_PROFILE` 是**单一显式 JSON**（可直接放 JSON，也可放文件路径；
相对路径基于 `cerebellum/`）。一旦设置，它就是所有已接线 kind 的唯一选择入口，旧的
`CEREBELLUM_SHADOW_WATCHER_PROFILE` 被忽略。未设置时完全保留旧行为：遥测按
`plugin.yaml` 的 `enabled` + 宿主 ROS/SDK 过滤，影子按旧 profile。

```json
{
  "schema": 1,
  "sample_interval_s": 10,
  "extensions": [
    {"kind": "telemetry", "id": "host_monitor"},
    {"kind": "shadow-watcher", "id": "demo_system0_observer",
     "protocol": "stdin-json-v1", "version": "0.1.0"},
    {"kind": "panel", "id": "shadow-watchers"},
    {"kind": "watcher", "id": "link", "protocol": "launch-provider-v1",
     "version": "1"},
    {"kind": "monitor", "id": "mid_term", "protocol": "launch-provider-v1",
     "version": "1"},
    {"kind": "action", "id": "action.builtin",
     "protocol": "action-policy-v1", "version": "1"},
    {"kind": "teleop", "id": "teleop.builtin",
     "protocol": "teleop-mapping-v1", "version": "1"},
    {"kind": "vla", "id": "lab-vla", "protocol": "vla-registry-v1"},
    {"kind": "rap", "id": "lab-rap", "protocol": "rap-connection-v1"}
  ]
}
```

> 示例里的 `lab-vla` / `lab-rap` 只是条目形状演示：仓库不随包任何
> `plugins/device_providers/*.json`。若本机没有对应 id 的只读 manifest，显式选择
> 这两个 id 会按未知 provider 使 `vla`/`rap` kind fail closed。使用前先放入本地
> 声明文件，或从 profile 中删掉这两条；不要把它们当成内置设备。

上面的 watcher/monitor/action/teleop 条目就是“保持内置”的显式写法；也可以把 id
换成可信委派变体或可信 motion provider（见上节）。只省略 watcher/monitor/
action/teleop 的条目 = 该 kind 未配置，仍用内置实现；省略 telemetry/shadow/
面板/MCP 工具集条目 = 不运行、不加载（等同全关，不回退旧默认）。写了该 kind 但
选中的 id 不在 profile 里、条目重复/冲突或 `enabled:false` 时，宿主拒绝该 kind，
不会回落到内置实现。
`{"kind": "watcher", "id": "link", "enabled": false}` 和
`{"kind": "action", "id": "action.bounded-dt", "enabled": false}` 都是显式禁用示例。

面板开关示例：`{"kind": "panel", "id": "shadow-watchers", "enabled": false}`
隐藏影子判定面板；统一 profile 省略 `panel` 条目等同全关（前端 `enabledPanelIds`
为空数组），但不影响 telemetry/shadow 的既有选择。默认（未设统一 profile）仍注册
随包面板清单的 `enabled` 值，旧部署行为不变。兼容兜底：默认/旧后端即使声明
`panel` 已接线但盘点里没有任何 panel 条目，前端仍按“未配置”显示默认面板；只有
显式 `source=unified` 的空 panel 列表才表示全关。

- `schema` 必须为整数 `1`。
- 每项必需 `kind` + `id`；`enabled`（默认 true）、`protocol`、`version` 可选。
  `human-input` 条目还可带 `channel`（本批仅 `operator_input`），把选中的包绑定到宿主
  真实受控输入通道；其他 kind 带 `channel` 会被诊断拒绝。
- `kind/id` 大小写不敏感判重；重复、未知 kind/id、越界/非法入口、协议或版本不匹配、
  缺依赖都会产生可见诊断。缺依赖的条目保留为 `enabled:false` 且不启动。对
  watcher/monitor，上述错误、重复或候选冲突还会把该 kind 标成 `blocked`：宿主拒绝
  该 kind 的启动，而不是回落到内置实现。
- `enabled:false` 是显式禁用：条目仍在盘点里可见，但该 id 不会被选中或执行。
- 启用顺序确定：按固定 kind 顺序，再按 id 排序。
- `sample_interval_s` 只作用于影子采样，范围 5–300 秒；`shadow-watcher` 仍受旧的
  16 个家族上限约束。
- 空 `extensions` 是合法的“全关”，不会回退旧 profile；对未提及的 watcher/monitor
  kind 仍保持内置（未配置语义）。
- 公开诊断会脱敏绝对路径；盘点不返回安装路径或可执行入口。

## Python 契约

`cerebellum/plugins/extensions.py`：

```python
from plugins.extensions import build_registry
registry = build_registry()                 # env / 只读清单，不 import 插件
registry = build_registry(launch_provider_root=extra_root)  # 测试/额外 data root
registry.register(spec)                     # 唯一键 kind + id
registry.resolve("telemetry", "host_monitor")
registry.unregister("telemetry", "host_monitor")
registry.inventory()                        # 无路径/秘密，HTTP 可直接用
registry.telemetry_manifests()              # 实际消费者查找路径
registry.shadow_profile()                   # -> 旧 ShadowWatcherService profile
registry.selected("watcher")                # 已启用的内置/变体 provider
registry.is_blocked("watcher")              # 重复/冲突/坏 profile -> True
```

`launch.providers.registry.ExtensionProviderLookup` 把该注册表接到实际生产
`_build_watcher_command` / `_build_monitor_command`：未配置的 kind 回落到
`BUILTIN_PROVIDER_CATALOG`，已配置则只接受选中且 `enabled` 的条目，blocked/禁用/不明确
一律抛错。`launch.providers.variants.DelegatedProvider` 是唯一的第三方声明入口。

`ExtensionSpec` 的公开面是 `kind/id/version/protocol/enabled/source`；`human-input`
绑定成功后额外暴露 `channel`。内部 `target`（`PluginManifest` / `ShadowPluginSpec` /
`HumanInputTarget` / `LaunchProvider` / `DelegatedProvider` / `ToolsetDescriptor` /
device provider / motion provider）不会出现在盘点里。注册表只负责选择与诊断，
**不加载代码、不启动线程、不碰设备**；host/core 权威与运动入口不变。

motion 侧的实际查找入口是 `plugins.motion_providers.resolve(registry, kind)`：
未配置的 kind 回落 builtin，已配置则只接受唯一启用且协议匹配的条目；blocked/
禁用/不明确/未知条目一律抛 `MotionProviderError`。`action_ops` 与 `runtime` 再把它
转成 503/拒绝启动；provider 的白名单覆盖仍由 host 逐项校验/clamp。

## 宿主 boot registry

所有已接线 kind 共用 `client.runtime.extension_registry()` 返回的**同一个** boot
registry：平台 import 期、`System0Registry` 创建之前构建一次；`/run` 的
watcher/monitor、影子服务、MCP toolset、action/teleop、VLA/RAP 与盘点都读它。MCP
装配不再 `refresh=True` 产生第二次解析。普通读取不重新解析
`CEREBELLUM_EXTENSION_PROFILE`，避免选择在 run 中途变化。

设备 provider 选择在 boot 冻结：`stop_background_services` 可清理并重建
telemetry/shadow/MCP 运行态，但 VLA/System0 的 provider 视图不会被热替换；重启时
`_freeze_device_specs` 把 boot 选择重新水合到 inventory，并要求改动 profile/清单/
endpoint 后重启。显式统一 profile 存在但 boot registry 不可用时，`/run` 及 motion
入口直接 fail closed，不会回落到内置实现。

## HTTP 契约

`GET /api/v1/extensions` 固定 200 只读盘点：

```json
{
  "schema": 1, "ok": true, "source": "unified",
  "extensions": [
    {"kind": "telemetry", "id": "host_monitor", "version": "1.0.0",
     "protocol": "plugin-manifest-v1", "enabled": true,
     "source": "unified-profile", "status": "running"}
  ],
  "kinds": [
    {"kind": "telemetry", "protocol": "plugin-manifest-v1", "wired": true,
     "blocked": false},
    {"kind": "watcher", "protocol": "launch-provider-v1", "wired": true,
     "blocked": false},
    {"kind": "panel", "protocol": "panel-manifest-v1", "wired": true,
     "blocked": false},
    {"kind": "action", "protocol": "action-policy-v1", "wired": true,
     "blocked": false},
    {"kind": "teleop", "protocol": "teleop-mapping-v1", "wired": true,
     "blocked": false}
  ],
  "diagnostics": [],
  "provider_diagnostics": []
}
```

`provider_diagnostics` 是 `diagnostics` 的脱敏子集（VLA/RAP 选择、坏声明、与用户持久行
的冲突），仅在非空时出现；`diagnostics` 同时包含同样的条目，旧客户端无需改动。

`GET /api/v1/shadow-watchers` 契约不变。`source` 为 `default` / `legacy` / `unified`；
每个条目的 `source` 为 `manifest` / `panel-manifest` / `builtin-provider` /
`launch-provider-package` / `legacy-shadow-profile` / `unified-profile`。

## 插件管理（managed profile）

### 文件、boot 与管理权

- 托管文件固定为既有数据根下的 `extension_profile.json`
  （`CEREBELLUM_DATA_ROOT` → `/data/cerebellum` → 仓库 `var/`）。它就是一个普通
  统一 Profile，只在 boot 读取。
- boot 在构建统一 registry **之前组合一次**：真实外部
  `CEREBELLUM_EXTENSION_PROFILE` 优先；否则托管文件存在时，进程把它的绝对路径注入
  `CEREBELLUM_EXTENSION_PROFILE`，使 runtime、`/run`、MCP 三个直读 env 的消费者看到
  同一份选择。管理权记录区分本进程注入与外部 env，重启不会把自身注入误认成外部值。
- `authority`：`env` = 外部 env（只读，POST 409）；`managed` = 本进程使用托管文件；
  `legacy` = 无外部 env 且无托管文件，按历史默认。`writable` 仅由 `authority != env`
  决定。保存永远不热替换 boot registry/选择；`pending_restart` 只比较 boot 有效选择与
  当前保存文件（规范选择签名），不是并发控制。
- 结构真损坏/缺失（坏 JSON、非 Profile、未知 raw 字段、非法 id、错误类型等）且
  `authority=managed` 时，`management.error` 明确给出脱敏诊断，`active_profile` 置
  `null`，绝不把 fail-closed 的空 registry 显示成“全部关闭”；`saved_profile` 为
  `null`，`draft_profile` 回退到无损 legacy 迁移 seed（见下）。
- 文档仍是可显示的 Profile、但候选引用/版本/consumer 约束失效（插件升级后候选消失、
  版本漂移、重复/冲突等）时，不替换成别的配置：`saved_profile` 与 `draft_profile`
  保留该文档的公开 Profile 字段（不含 target/路径/endpoint/凭据/未知 raw 字段），
  同时给出脱敏 `error`；`active_profile` 仍按 inventory 描述 boot 实际注册成功的
  选择。用户可只删除/修正坏条目后再提交；POST 仍用同一校验器，未修正时 400。

### `GET /api/v1/extensions/manage`

响应 = 原 `GET /api/v1/extensions` 的 `schema/ok/source/kinds/extensions/diagnostics`
+ `candidates` + `management`：

```json
{
  "schema": 1, "ok": true, "source": "unified",
  "kinds": [{"kind": "watcher", "protocol": "launch-provider-v1",
             "wired": true, "blocked": false}],
  "extensions": [
    {"kind": "watcher", "id": "link", "version": "1",
     "protocol": "launch-provider-v1", "enabled": true,
     "source": "unified-profile", "status": "selected",
     "status_scope": "selection"}
  ],
  "diagnostics": [], "provider_diagnostics": [],
  "candidates": [
    {"kind": "watcher", "id": "link", "version": "1",
     "protocol": "launch-provider-v1", "source": "builtin-provider",
     "base": "link"},
    {"kind": "watcher", "id": "quiet_link", "version": "1",
     "protocol": "launch-provider-v1",
     "source": "launch-provider-package", "base": "link"}
  ],
  "management": {
    "authority": "managed", "writable": true,
    "pending_restart": false,
    "active_profile": {"schema": 1,
                       "extensions": [{"kind": "watcher", "id": "link"}],
                       "sample_interval_s": 10.0},
    "saved_profile": {"schema": 1,
                      "extensions": [{"kind": "watcher", "id": "link"}]},
    "draft_profile": {"schema": 1,
                      "extensions": [{"kind": "watcher", "id": "link"}]},
    "legacy_shadow_override": false
  }
}
```

- `extensions[].status_scope`：`runtime` 仅 telemetry/shadow-watcher；其余为
  `selection`。原 `status` 语义不变。
- `candidates` 是所有已安装可信候选的公开字段（`kind/id/version/protocol/source`，
  必要时 `detail`），不含 `target`、安装/代码路径、endpoint 或凭据。
  watcher/monitor 额外带 `base`：内置自身 id，或委派变体的声明 `base`；UI 可用它
  处理同 base 互斥。仅存在于各 `plugins/*` 可信包的候选才出现；profile 不能安装、
  下载或加载代码。
- `management.active_profile` 是 boot 实际有效的选择（legacy 可为 `null`）；
  `saved_profile` 是托管文件内容或 `null`；`draft_profile` 是保存文件或 legacy
  无损迁移 seed，可直接编辑后提交。三者都是 Profile 内容，不暴露文件路径或内联
  凭据。

### `POST /api/v1/extensions/manage`

请求体是完整 Profile（结构见上节）。只保存，不热应用：

```json
{"schema": 1, "extensions": [
  {"kind": "telemetry", "id": "host_monitor"},
  {"kind": "watcher", "id": "link"}
]}
```

成功 `200`：

```json
{"ok": true, "application": "restart-required",
 "management": {"authority": "legacy", "writable": true,
                "pending_restart": true, "active_profile": null,
                "saved_profile": {"schema": 1, "extensions": [
                  {"kind": "telemetry", "id": "host_monitor"},
                  {"kind": "watcher", "id": "link"}]},
                "draft_profile": {"schema": 1, "extensions": [
                  {"kind": "telemetry", "id": "host_monitor"},
                  {"kind": "watcher", "id": "link"}]},
                "legacy_shadow_override": false}}
```

- `application` 按本次 Profile 的规范有效选择与 boot 有效选择比较：相同
  `unchanged`（文件仍会落盘，只是无需重启），不同 `restart-required`。是否提示
  重启只以保存回执/GET 的 `management.pending_restart` 为准，不从 `application`
  推导第二套结论；UI 保存后刷新 `GET /manage` 读取该字段。
- 校验只做一次入口干跑（复用 `build_registry` 与真实 consumer 查找，不复制业务
  校验）：未知/重复 kind/id、坏协议/版本、非法/额外字段、candidate 冲突、同 base
  多启用 launch 变体、多个启用 action/teleop 等一律 `400 + diagnostics`，文件字节
  不变；显式 `enabled:false` 是合法“有意关闭”，不报错。已有且与 profile 无关的
  候选发现诊断会与空 profile 基线相减，不阻塞保存。
- 外部 env 管理时 `409 + diagnostics`；写失败 `500 + diagnostics`。错误体只含脱敏
  diagnostics。
- 请求体上限与 boot 文件一致（64 KiB）；写入用既有
  `data_sources.json_store.write_json` 原子替换，路径/临时文件/异常不回显。
  成功响应里的 `management` 与 GET 同构。

### legacy 无损迁移 seed

托管文件不存在且没有外部 env 时，`draft_profile` 从 boot 的默认选择生成：

- 只保留当前 enabled 的 telemetry/panel/shadow-watcher 条目；panel 省略即全关，
  因此不会把已关闭面板带入。ROS/SDK 宿主过滤掉的 telemetry 不迁移，避免重启后
  自动启用。
- watcher/monitor 保留全部当前内置 wire 选项（6 watcher + 2 monitor，不代表同时
  运行）；action/teleop 保留 builtin identity；`sample_interval_s` 取 boot 影子
  采样间隔。
- 不钉 `version`；VLA/RAP/MCP-toolset/human-input 在 legacy boot 未注册，seed 中保持
  未配置，因此不会改写普通用户的 `vla_backends.json` / `system0-connections.json`。
- 旧 `CEREBELLUM_SHADOW_WATCHER_PROFILE` 被统一 profile 接管时，
  `management.legacy_shadow_override=true`；纯显示 label 不进入 Profile schema。

## 前端面板契约

- 前端只读 `GET /api/v1/extensions`，不新增开关接口，也不接收服务器下发的脚本/
  动态 import；可信代码只能随包构建进 `web/src/panels/contributions/`。
- `panelEnabledIdsFrom(payload)`：没有 `panel` wired（旧后端/未配置）→ `null` =
  默认面板全显；有 panel wired → 白名单（空数组 = 全关），只认
  `enabled=true` 且 `status` 不是 disabled/error/unavailable/rejected 的条目。
- 404 = 旧后端 → 默认面板；网络/5xx/坏 JSON、`source=unavailable`、`ok=false`
  → 保留最后一次有效 profile，绝不把一次空错误当成“全关”。
- profile 关掉面板即不挂载组件，面板自身的轮询也不会启动。

## XR Harness 启动

- XR Harness 从 checkout 加载 `plugins/extensions.py`、可信代码和插件清单。
  `start_background_services()` 刷新注册表，遥测先起、影子后起。
  watcher/monitor 仍由每次 run 的 host 启动。
- 通过站点文件中的 `environment` 设置 `CEREBELLUM_EXTENSION_PROFILE`。
- 清理可重复：`stop_background_services()` 停影子 worker、停插件、丢弃注册表缓存；
  下一次启动按当前 env 重新选择。没有在线安装或代码热装卸。
