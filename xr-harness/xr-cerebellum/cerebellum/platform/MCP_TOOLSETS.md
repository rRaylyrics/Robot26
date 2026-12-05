# 受信任 MCP 工具集（第一批）

`platform/mcp_toolsets.py` 是一个**只读、显式选择、进程内受信任**的工具集
provider。它不新增 MCP server、动态安装器、设备句柄、写 API、租约或 actor 权限；
HTTP `/mcp`（`agent_mcp.rpc`）与独立 `platform_mcp` stdio/HTTP
（`platform_mcp.build_mcp`）都从这一份 provider 取 `tools/list` 与 `tools/call`。

## 默认关闭与选择

选择入口仍是既有的统一扩展文档，不新增 env：

```json
{
  "schema": 1,
  "extensions": [
    {"kind": "mcp-toolset", "id": "sample.readonly"}
  ]
}
```

设置 `CEREBELLUM_EXTENSION_PROFILE` 为上述 JSON（或指向该 JSON 的路径）后，
两个入口都由**同一个已构建 `ExtensionRegistry` 的 `selected("mcp-toolset")`**
决定 `tools/list` 与 `tools/call`。未设置、`enabled:false`、重复、未知 id、
协议/版本不匹配、声明式 manifest 损坏都 fail closed：整类工具集不暴露；
disabled 条目仍可在 `/api/v1/extensions` 看到，但 `callable:false`、`tools:[]`。
无效条目只产生诊断，不影响 core wire、RAP 或冻结 profile。

## Registry 接线

本批把 `mcp-toolset` 从 reserved 提升为 wired kind：

* `plugins/extensions.py` 的 `WIRED_KINDS` / `KIND_PROTOCOLS` 纳入
  `mcp-toolset`（`mcp-toolset-v1`），`FAIL_CLOSED_KINDS` 与 watcher/monitor
  一样在重复/损坏/未知时 block 整个 kind。
* 候选来自真实 plugins 子目录
  `plugins/mcp_toolsets/<id>/manifest.json`。manifest 只允许
  `kind/id/version/protocol/enabled` 五个字段，只按 id 选择
  `platform/mcp_toolsets.py` 已内置的受信任 descriptor；不能声明入口、
  导入代码、持有设备句柄或客户端写引用。目录名必须等于 id。
* `build_registry()` 以 builtin priority 加入该候选源；统一 profile 选中时把
  descriptor 作为私有 `target` 注册。没有统一 profile 时该 kind 保持默认关闭。
* `inventory()` 对 `mcp-toolset` 给出 `callable` 与真实 `tools`；blocked/disabled
  时为空。

`platform/mcp_toolsets.py` 不再为生产入口解析 profile：

```python
from mcp_toolsets import (
    registry_lookup,                 # 启动时构建一次 registry 并快照 selected
    lookup_from_extension_registry,  # 复用注入的唯一 registry
    register_candidates,             # 兼容旧桥接/测试
)
```

`profile_lookup()` / `startup_lookup()` 仅为旧 module import 兼容保留；
`startup_lookup()` 现在也走 registry。

### 中央集成接线（HTTP 入口）

平台进程（`client/runtime.py`）在 `start_background_services()` 里先调用一次
`_assemble_mcp_toolset_lookup()`：它 `_extensions_registry(refresh=True)` 构建
唯一 registry，再用 `lookup_from_extension_registry(registry)` 快照
`selected("mcp-toolset")`，存为 `_mcp_toolset_lookup`。后续插件启动复用同一
registry（不再 refresh/二次解析）。`routes/post_dispatch_mixin.py` 的 `/mcp`
分支把同一 lookup 通过 `agent_mcp.rpc(..., toolset_lookup=...)` 透传到
`tools/list` 与 `tools/call`。普通 core 工具和冻结 manifest 的 `tools/call`
在名称检查阶段就返回；空选择也不会构造 provider。

### 中央集成接线（stdio/streamable-HTTP 入口）

`platform_mcp.build_mcp(..., toolset_lookup=...)` 接受同进程注入的同一 lookup。
独立进程无法共享对象时，它在构建期按同一 `build_registry()` / manifest 规则
**只装配一次** `registry_lookup()`，之后所有调用复用；不按请求重读 profile，
也不使用第二套解析器。`app.toolset_registry` 暴露本次 registry 供诊断。

### 双入口配置命令

```bash
export CEREBELLUM_EXTENSION_PROFILE='{"schema":1,"extensions":[{"kind":"mcp-toolset","id":"sample.readonly"}]}'

# HTTP /mcp：平台进程启动时装配一次 registry lookup
python3 cerebellum/platform/server.py           # 生产兼容入口（client.http_api.main）

# 独立 stdio 适配器（同一 builder/manifest 规则，构建期装配一次）
python3 cerebellum/platform/platform_mcp.py \
  --url https://127.0.0.1:5006 --insecure --transport stdio

# 独立 streamable-HTTP（8010，仍复用平台 /mcp 的同一工具面）
python3 cerebellum/platform/platform_mcp.py \
  --url https://127.0.0.1:5006 --insecure --transport streamable-http
```

诊断统一以 `[mcp-toolsets] ...` 打到 stderr，同一进程内去重；`build_mcp`
还会把本次诊断放入 `app.toolset_diagnostics`，lookup 带有
`lookup.diagnostics` / `lookup.extension_ids`。XR Harness 从同一份 checkout
加载 `platform/mcp_toolsets.py` 和 `plugins/mcp_toolsets/` 中的代码及清单。


## 命名规则

工具名固定为 `toolset_<namespace>_<action>`，其中 `<namespace>` 由 toolset id
规范化得到。例如 `sample.readonly` 只能声明
`toolset_sample_readonly_*`。provider 拒绝：

* 不带 toolset 命名空间的名字（如 robot 的 `toolset_health`）；
* 不属于该 id 命名空间的名字；
* 与五个 compact wire 名、`CORE_TOOL_SPECS` 隐藏别名、`xr.*`、设备派生
  `rap_*` 冲突的名字。

冲突的工具只跳过自身并留下诊断，不会让其它工具或 core 面失败。

## 样板

`sample.readonly` 默认 `enabled:false`，仅包含纯数据只读工具：

| 工具 | 作用 |
|---|---|
| `toolset_sample_readonly_describe` | 返回工具集元数据；无参数、无设备访问 |
| `toolset_sample_readonly_echo` | 原样返回 `message`，用于验证 schema/调用链 |

handler 只收到 JSON 参数对象；不注入 `ControlPlaneClient`、设备句柄、写入口、
租约或 token。身份/运行时字段（`actor`、`owner`、`lock_token`、`runtime` 等，
含嵌套 payload）在 schema 校验前被既有 policy 拒绝。schema 校验复用
`agent_mcp._argument_error`。stdio 入口与 HTTP 一样不物化 schema 默认值：
调用方省略可选字段时，FastMCP 物化的私有哨兵会被丢弃；工具集 schema 是闭合的
（`additionalProperties:false`），stdio 侧也会禁止 FastMCP 默认的“忽略多余字段”，
多余参数在 HTTP 与 stdio 都返回失败。

单次调用超时/异常只返回该工具的 `toolset_timeout` / `toolset_error`，不影响
同工具集其它工具或五个 wire 工具。每个工具最多同时运行
`DEFAULT_MAX_INFLIGHT_PER_TOOL` 个 handler；超时后 worker 在真正退出前仍占用
该工具的槽位，超限调用返回有界 `toolset_busy`（只影响该工具）。handler 异常
只回固定文案，不把异常字符串（可能含 token/路径/设备数据）返回给客户端。

## 冻结 profile

`X-Tool-Profile` 与 `CEREBELLUM_TOOL_PROFILE` 的既有 manifest 路径不变：

* HTTP `/mcp` 的 `tools/list` 只列 manifest 的 `specs`；
* `tools/call` 先按 manifest 名称和 `groups` 鉴权，未列出的样板工具直接
  `PermissionError`；
* `platform_mcp.build_mcp` 在显式 profile 分支早退，不注册工具集。

因此样板工具默认不会扩大任何已冻结 Agent profile 的许可范围。
