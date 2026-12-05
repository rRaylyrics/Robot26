# MCP 工具集清单与静态扩展

[English](README.md) | 中文

本目录为统一扩展注册表的 `mcp-toolset` 提供声明式候选项。每个直接子目录按其 ID 命名，内含一份 `manifest.json`。

```json
{
  "kind": "mcp-toolset",
  "id": "demo.readonly",
  "version": "1.0.0",
  "protocol": "mcp-toolset-v1",
  "enabled": false
}
```

清单只包含数据，没有路径、模块、入口、可调用对象、设备句柄或客户端写引用。发现过程读取 JSON，不执行清单内容或启动 worker。

## 实现位置

- `sample.readonly` 是 `platform/mcp_toolsets.py` 中的内置描述符。独立或精简镜像即使没有 `plugins/`，也保留旧行为。
- 其他可信描述符放在本包的 `_contrib/` 下。`_contrib/__init__.py` 的 `LOADERS` 允许名单列出小型加载函数，每个函数只执行一个固定的相对导入。宿主 provider 导入该包并取得描述符。清单无法扩展模块允许名单。
- 新增工具集时，在 `_contrib/` 加模块，在 `LOADERS` 加固定的加载函数，再添加纯数据的 `<id>/manifest.json`。单个扩展导入失败只产生脱敏的诊断类别，其他扩展继续工作。描述符使用宿主的 `ToolsetDescriptor` 和 `ToolSpec` 类型，注册目标和校验仍由宿主管理。

内置示例 `demo.readonly` 只提供 `toolset_demo_readonly_describe`，是无设备、API、网络、写入或外部依赖的纯数据只读工具。清单设为 `enabled:false`，旧版和默认路径均不注册它。

## 选择工具集

通过 `CEREBELLUM_EXTENSION_PROFILE` 选择。

```json
{
  "schema": 1,
  "extensions": [
    {"kind": "mcp-toolset", "id": "sample.readonly"},
    {"kind": "mcp-toolset", "id": "demo.readonly"}
  ]
}
```

同一配置档可同时选择两个工具集。工具叠加且命名空间独立。未设置统一配置档时，所有候选项保持关闭。禁用项仍显示在清单中，但不会公开工具。未知 ID、重复项、清单键或大小不受支持、版本或协议不符会拒绝整个 `mcp-toolset` 类别。单个插件扩展出错只产生诊断，内置示例和核心 MCP 协议仍可用。

HTTP `POST /mcp`（`agent_mcp.rpc`）与独立 `platform_mcp` 的 stdio/streamable HTTP 适配器（`platform_mcp.build_mcp`）使用同一宿主选择路径。工具只接收 JSON 参数对象。JSON Schema 校验、命名规则、工具并发限制、诊断以及超时和异常隔离均由 `platform/mcp_toolsets.py` 管理。

## 部署

XR Harness 从 checkout 的 `plugins/mcp_toolsets/` 加载静态 `_contrib/` 代码和各工具集的 `<id>/manifest.json`。
