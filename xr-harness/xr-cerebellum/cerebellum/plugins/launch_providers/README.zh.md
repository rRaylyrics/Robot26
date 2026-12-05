# `plugins/launch_providers/` — watcher/monitor 生产包（只数据）

[English](README.md) | 中文

这里存放随包的可信 **watcher/monitor 委派声明**。它不是第二套 argv 生成器：
真正的命令仍由 `cerebellum/platform/launch/providers/BUILTIN_PROVIDER_CATALOG`
渲染，host 仍负责准入、哨兵/文件/env、锁、起停和回收。

```text
plugins/launch_providers/
  manifests/
    quiet_link.json       # watcher, base=link
    strict_rules.json     # watcher, base=rules
    wide_monitor.json     # monitor, base=mid_term
  profiles/example.json   # 统一 profile 示例（选中上面两个固定例子）
  catalog.py              # 只读 discovery + 闭合清单校验
```

## 清单 schema（闭合）

`manifests/<id>.json`（也支持其它插件家族用的 `<id>/manifest.json`），未知键直接拒绝：

| 键 | 必填 | 含义 |
|---|---|---|
| `schema` | 是 | 固定为整数 `1` |
| `kind` | 是 | `watcher` / `monitor` |
| `id` | 是 | 稳定 id，须等于文件名；`[a-z][a-z0-9_.-]{0,63}` |
| `version` | 否 | 默认 `1`，与 profile 的 `version` 对账 |
| `protocol` | 否 | 固定 `launch-provider-v1` |
| `base` | 是 | 必须指向内置 runner（不能是 `agent`/`none`） |
| `overrides` | 否 | 只允许判定节奏（watcher）或监视节奏/展示参数（monitor） |
| `label` / `description` | 否 | 只用于盘点/文档，最多 200/500 字符 |
| `enabled` | 否 | 元数据，默认 false；**不能**凭它自启用，只有统一 profile 能选中 |

**没有** `entry`、`module`、`target`、`argv`、`command`、路径、文件、env、密钥或
权限字段。磁盘清单不能执行代码，也不会拿到
`WatcherLaunchContext`/`MonitorLaunchContext`（其中有哨兵路径、run 目录、设备地址
和单次 run 的 VLM key）。overrides 由 `launch.providers.variants` 用与进程内可信
委派完全相同的 allowlist 校验；越界/未知键让该包整体失效并产生诊断。

**host safety 不在委派范围**：`enforce_stop`、`motion_judge_*`、`home_judge_*`、
`watcher_states`、确认阈值、`watcher_scheme`/`watcher_type`、`execution_scheme` 和
设备地址（如 `motion_addr`）始终取自本 run 的 admission context。声明里出现这些键会
被拒绝，诊断只带固定键名，不回显声明值/路径；该包不会进入候选，profile 选中它时
fail closed。watcher 只保留 `judge_interval_s`，monitor 只保留
`mid_term_s`/`long_term_midterms`/`monitor_params`。

## 默认行为与 profile

- 默认（未设 `CEREBELLUM_EXTENSION_PROFILE`）：示例包以 `enabled=false` 出现在只读
  盘点里，**不会**选中；watcher/monitor 仍走原来的内置 catalog。
- 统一 profile 选中包 id 后才生效：

```bash
CEREBELLUM_EXTENSION_PROFILE=plugins/launch_providers/profiles/example.json \
  python -m client serve ...
```

`profiles/example.json` 选中 `watcher/quiet_link` + `monitor/wide_monitor`。`/run`
的 wire 不变（`watcher_scheme=link`、`monitor=mid_term`）；host 通过统一 registry
解析到唯一一个委派到该 base 的变体，再调用内置 builder。若同一 base 有多个启用
变体，或既有内置条目又有委派变体，视为不明确并 fail closed；显式 `enabled:false`、
坏清单、重复/冲突候选同样拒绝发车，不会默默回落到内置命令。

新增一个可信包 = 在本目录加一份 JSON 清单（需要时加 profile 行）；不需要改
`extensions.py`、`run_launch.py` 或平台 wire。
