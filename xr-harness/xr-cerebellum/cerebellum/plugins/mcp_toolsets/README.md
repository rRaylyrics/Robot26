# MCP toolset manifests and static contributions

English | [中文](README.zh.md)

This directory is the declarative candidate source for the unified extension
registry's `mcp-toolset` kind.  Each immediate subdirectory contains one
`manifest.json` named after its id:

```json
{
  "kind": "mcp-toolset",
  "id": "demo.readonly",
  "version": "1.0.0",
  "protocol": "mcp-toolset-v1",
  "enabled": false
}
```

The manifest is **data only**.  It has no path, module, entry point, callable,
device handle or client write reference.  Discovery reads JSON and never
executes manifest content or starts a worker.

## Where the implementation lives

* `sample.readonly` is the historical, built-in descriptor in
  `platform/mcp_toolsets.py`.  It stays available when the `plugins/` directory is missing.
* Additional trusted descriptors ship **inside this package** under
  `_contrib/`.  The package's `_contrib/__init__.py` owns an explicit Python
  allowlist (`LOADERS`) of tiny loader functions; each performs one fixed
  relative import inside the function.  The host provider imports exactly that
  package and asks it for descriptors.  A manifest cannot add a module to the
  allowlist.
* Adding a toolset is therefore a plugin-package change only: add a module
  under `_contrib/`, add one fixed loader function to `LOADERS`, and add the
  data-only `<id>/manifest.json`.  A broken import in one contribution is
  isolated and reported as a redacted category; it cannot hide healthy
  siblings.  No platform selection branch or second loader is added.  Every
  descriptor is built with the host's own `ToolsetDescriptor` / `ToolSpec`
  types, so registry target identity and validation stay host-owned.

`demo.readonly` is the bundled example: one pure-data read-only tool,
`toolset_demo_readonly_describe`, with no device/API/network/write/external
dependency.  It is `enabled:false` in its manifest and is not registered by the
legacy/default path.

## Selection

Selection still goes through `CEREBELLUM_EXTENSION_PROFILE`:

```json
{
  "schema": 1,
  "extensions": [
    {"kind": "mcp-toolset", "id": "sample.readonly"},
    {"kind": "mcp-toolset", "id": "demo.readonly"}
  ]
}
```

Both toolsets can be selected in the same profile; their tools are additive and
namespace-isolated.  Without a unified profile every candidate stays off (the
legacy/default registry does not register this kind).  A disabled entry stays
visible in inventory but exposes no tools.  Unknown ids, duplicate entries,
unsupported manifest keys/size, and version/protocol mismatches fail closed for
the whole `mcp-toolset` kind.  A broken plugin contribution is only a diagnostic:
the built-in sample and the core MCP wire keep working.

Both production entries consume the same host selection path: HTTP `POST /mcp`
(`agent_mcp.rpc`) and the standalone `platform_mcp` stdio/streamable-HTTP
adapter (`platform_mcp.build_mcp`).  Tool calls receive only a JSON arguments
object; JSON Schema validation, naming rules, per-tool concurrency limits,
diagnostics and timeout/exception isolation remain in `platform/mcp_toolsets.py`.

## Deployment

XR Harness loads the static `_contrib/` code and each `<id>/manifest.json`
from `plugins/mcp_toolsets/` in the checkout.
