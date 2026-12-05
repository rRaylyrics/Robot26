"""VLA 后端注册表：加载 / 校验 / upsert / delete / probe 全链。

职责边界（Step 2/4 从 server.py 平移拆出，行为零变化、wire 协议零变化）：
- 本模块是 vla_backends.json 注册表的唯一主人：读路径（mtime+size 键控缓存）、
  写路径（原子落盘 + 缓存失效）、WebUI「自定义 VLA 接入」面板的 upsert/delete
  入口校验，以及「测试连接」的 TCP/WebSocket 握手探针，全部在这里。
- server.py 只保留 /vla/* 的 HTTP 分发与错误码映射（400 ValueError/TypeError、
  500 OSError 双档不变）；注册表逻辑不再散在 server 里。
- 不 import server（严禁循环依赖）。对 server 状态的唯一依赖是「运行中任务
  正在用哪个后端」（删除保护），以参数形式由调用方注入（delete_vla_backend
  的 active_backend），注册表模块本身不持有任何任务运行态。
- 文件读写原语复用同级 json_store（read_dict / write_json），与 Step 1/4 的
  收敛方向一致；本模块只保留注册表特有的形状校验与业务规则。

迁移来源（server.py 2026-08 拆分盘点，符号 → 本模块公开名）：
- VLA_BACKENDS_PATH / VLA_BACKENDS_VOLUME_PATH / VLA_BACKENDS_BAKED_PATH /
  _VLA_BACKENDS_LOCK / _VLA_BACKENDS_CACHE → 同名常量与模块状态（锁与缓存
  的名字刻意原样保留：写穿/失效点全部随迁到同一把锁下，语义与既有注释里
  「以 _VLA_BACKENDS_CACHE 为模板」的指代保持可 grep）；
- _builtin_vla_backends / _read_vla_backends_file / _vla_backends /
  _vla_backends_write_path / _load_vla_registry_document /
  _write_vla_registry_document → builtin_vla_backends / read_vla_backends_file /
  vla_backends / vla_backends_write_path / load_vla_registry_document /
  write_vla_registry_document；
- _validate_vla_profile_document / _sanitize_vla_backend_entry /
  _upsert_vla_backend / _delete_vla_backend / _probe_vla_endpoint →
  validate_vla_profile_document / sanitize_vla_backend_entry /
  upsert_vla_backend / delete_vla_backend（新增 active_backend 参数，见上）/
  probe_vla_endpoint；
- server 侧历史调用名（_vla_backends 等）经 import 别名保住，端点代码零改动
  （删除调用点补传 active_backend 一处除外）。

缓存与失效模型（迁移后逐点保真）：
- 读：vla_backends() 以 (st_mtime_ns, st_size, provider_token) 为键写穿
  _VLA_BACKENDS_CACHE，同键命中直接返回旧 dict；任何候选文件 mtime/size 变化
  即自然失效。provider_token 记录统一 profile 与受信清单的身份，所以运行期
  改 profile/清单、或注入统一 registry，也会在下一个读请求重建合并视图
  （set_device_provider_registry / refresh_device_providers 额外显式清缓存）。
- 写：write_vla_registry_document() 原子落盘后在同一把 _VLA_BACKENDS_LOCK 下
  清空缓存，下一个读请求重读文件——与「运维手改 json」等价。
- 首次开机播种：读路径发现持久卷文件不存在时，从仓库默认文件复制一份，
  运维可在机器人宿主机上直接编辑。
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import socket
import sys
import threading
import time
import uuid
from urllib.parse import urlparse

from data_sources.data_root import data_path
import data_sources.json_store as json_store

# 平台根目录（与 server.EXAMPLES 同源同值：同读 CEREBELLUM_PLATFORM_DIR 环境变量、
# 同默认 /opt/xr-cerebellum/platform）。刻意独立读取而非 import server（循环依赖
# 禁令）；两侧都在各自 import 时求值、运行期无人重绑，取值恒一致。
_PLATFORM_DIR = os.environ.get("CEREBELLUM_PLATFORM_DIR", "/opt/xr-cerebellum/platform")

# ─── VLA backend registry ─────────────────────────────────────────────────────
# The allowlisted VLA backends now live in a JSON registry file instead of code,
# so anyone can add/replace an inference endpoint without touching this module:
#
#   {
#     "version": 1,
#     "default": "default-vla",
#     "backends": [
#       {"id": "...", "label": "...", "uri": "ws://host:port",
#        "env_override": "VLA_XXX_URI", "transport": "harrix-msgpack",
#        "rtc": false, "image_passing_mode": "base64",
#        "action_horizon": 32, "skip_first_step": true,
#        "notes": "部署/检查点备注（可选）",
#        "description": "给操作员看的端点说明（可选）",
#        "version": "checkpoint-2026-09",
#        "capabilities": ["dual-arm", "rtc"]},
#       ...
#     ]
#   }
#
# Resolution order:
#   1. $VLA_BACKENDS_PATH            — explicit file path (operator override)
#   2. /data/cerebellum/vla_backends.json — persistent volume; edit this
#      file on the robot host (it survives container rebuilds) and GET /config
#      re-reads it (mtime-cached), so backend changes apply WITHOUT a rebuild.
#   3. {平台根目录}/vla_backends.json — baked-in default, seeded onto the volume
#      on first boot when the volume copy does not exist.
#   4. built-in fallback.
#
# `env_override` lets each URI still be overridden per deployment via environment
# variables (e.g. VLA_BACKEND_URI), preserving the old behavior. The optional
# non-secret metadata fields (`notes`, `description`, `version`, `capabilities`)
# are validated and bounded on WebUI/CLI/MCP upsert; legacy `note` is accepted
# as an input alias. Unknown fields are ignored; unknown transport names are passed
# through to the motion loop for cerebellum_robot to interpret.
# See docs/reference/VLA_BACKENDS.md for the full registry + protocol reference.
VLA_BACKENDS_PATH = os.environ.get("VLA_BACKENDS_PATH", "")
VLA_BACKENDS_VOLUME_PATH = data_path("vla_backends.json")
VLA_BACKENDS_BAKED_PATH = f"{_PLATFORM_DIR}/vla_backends.json"
_VLA_BACKENDS_LOCK = threading.RLock()
_VLA_BACKENDS_CACHE = {"key": None, "data": None}

# Trusted declarative providers (plugins/device_providers.py).  The default is
# None: the module reads the existing unified extension profile and trusted
# manifests.  Tests (and the future central registry bridge) may inject an
# ExtensionRegistry here without changing the production environment.
_DEVICE_PROVIDER_REGISTRY = None
_DEVICE_PROVIDER_DIAGNOSTICS: tuple[str, ...] = ()


def _safe_provider_diagnostics(values) -> tuple[str, ...]:
    """Sanitize provider diagnostics for the public read/API surface."""
    try:
        from plugins import device_providers as providers
        return providers.public_diagnostics(values)
    except Exception:  # pragma: no cover - plugins import is the normal case
        return tuple(str(value) for value in values or ()
                     if str(value or "").strip())


def _provider_cache_token():
    """Inputs that make the merged provider view change without a file edit."""
    try:
        from plugins import device_providers as providers
        return (id(_DEVICE_PROVIDER_REGISTRY), providers.selection_token())
    except Exception as exc:  # noqa: BLE001 - token must never break a read
        return (id(_DEVICE_PROVIDER_REGISTRY), "unavailable",
                type(exc).__name__)


# Metadata is intentionally small and boring: it is operator-facing context,
# not a second prompt/configuration channel.  Keeping the limits here (rather
# than only in the WebUI) means hand-edited registries and CLI/MCP callers get
# the same bounded wire shape.  The values are generous enough for a model
# checkpoint note and a capability manifest while preventing an accidental
# multi-megabyte /config response.
VLA_METADATA_TEXT_MAX = 500
VLA_METADATA_VERSION_MAX = 120
VLA_METADATA_CAPABILITY_MAX = 120
VLA_METADATA_CAPABILITIES_MAX_ITEMS = 64
VLA_METADATA_CAPABILITIES_MAX_BYTES = 8192


def builtin_vla_backends() -> list[dict]:
    # Zero-config fallback used ONLY when no registry file exists at all —
    # and even then it carries no baked-in address: the platform ships with
    # no default VLA endpoint. Operators either save one via the WebUI
    # registry editor (`POST /vla/backends`) or pre-seed this legacy entry
    # with VLA_BACKEND_URI at container start.
    uri = os.environ.get("VLA_BACKEND_URI", "").strip()
    if not uri:
        return []
    return [
        {
            "id": "default-vla",
            "label": "Default VLA (environment)",
            "uri": uri,
            "transport": "harrix-msgpack",
            "image_passing_mode": "base64",
        },
    ]


def read_vla_backends_file(path: str) -> dict | None:
    # 读原语平移 json_store.read_dict（缺文件/坏 JSON/顶层非 dict 一律 None），
    # 这里只保留业务形状校验：registry 文档必须带 backends 列表。
    value = json_store.read_dict(path)
    if value is None:
        return None
    backends = value.get("backends")
    if not isinstance(backends, list):
        return None
    return value


def _apply_env_overrides(backends: list[dict]) -> list[dict]:
    overridden = []
    for entry in backends:
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id", "")).strip().lower()
        # Keep the runtime allowlist aligned with upsert validation.  A
        # hand-edited malformed ID should not become the selected default (or
        # be mistaken for a usable backend by /run).
        if not entry_id or not re.match(r"^[a-z0-9][a-z0-9_\-]{0,63}$", entry_id):
            continue
        item = dict(entry)
        item["id"] = entry_id
        if item.get("transport") == "wallx-public-v2":
            item["image_passing_mode"] = "jpeg_bytes"
        env_key = str(item.get("env_override", "")).strip()
        if env_key and os.environ.get(env_key):
            item["uri"] = os.environ[env_key]
        item["uri"] = str(item.get("uri", "")).strip()
        parsed = urlparse(item["uri"])
        if (not item["uri"] or parsed.scheme not in {"ws", "wss"}
                or not parsed.netloc):
            continue
        overridden.append(item)
    return overridden


def _default_vla_backend_id(backends: list[dict], configured_default: str) -> str:
    """Resolve a registry default against the *effective* backend IDs.

    Registry files are operator-editable JSON, so a malformed/partially
    migrated entry must not make /config fail (or manufacture the historical
    ``default-vla`` fallback).  Callers normally pass the URI-filtered list, but
    this helper is deliberately defensive and accepts arbitrary list values.
    """
    ids = {
        str(item.get("id") or "").strip().lower()
        for item in (backends or [])
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    }
    # An empty registry is a valid first-boot state.  Returning the historical
    # ``default-vla`` sentinel here made /config advertise a backend that was not
    # present in ``by_id``; the next /run then failed with a confusing
    # "unknown VLA default-vla".  Keep the default empty until an operator seeds
    # or registers an actual endpoint.  Once at least one entry exists, retain
    # the configured/env selection and deterministic first-id fallback.
    if not ids:
        return ""
    requested = (os.environ.get("VLA_BACKEND") or configured_default or "").strip().lower()
    return requested if requested in ids else sorted(ids)[0]


def _normalize_registry_document(value: dict | None) -> dict | None:
    """Return a safe registry-document view with a non-phantom ``default``.

    ``default`` is metadata, not an independent source of truth: it is valid
    only when it names an effective backend (one with a usable URI after
    ``env_override`` is applied).  Older files frequently contain
    ``default: default-vla`` next to ``backends: []``; normalize that to the empty
    string while preserving all other document/entry fields for a later merge
    update.  Returning a copy also keeps callers from mutating the JSON object
    cached by ``json_store``/tests.
    """
    if not isinstance(value, dict) or not isinstance(value.get("backends"), list):
        return None
    document = dict(value)
    raw_backends = [dict(item) for item in value.get("backends", [])
                    if isinstance(item, dict)]
    document["backends"] = raw_backends
    # URI filtering is intentionally only used to resolve the default.  The
    # raw list remains intact so an operator can repair an entry in-place and
    # so upsert's merge semantics do not silently delete unknown fields.
    effective = _apply_env_overrides(raw_backends)
    document["default"] = _default_vla_backend_id(
        effective, str(value.get("default") or "")
    )
    return document


def refresh_device_providers() -> None:
    """Drop the merged VLA cache and its diagnostics.

    Call this after changing ``CEREBELLUM_EXTENSION_PROFILE`` or the trusted
    manifest directory in-process: the next :func:`vla_backends` read rebuilds
    the merged view.  In normal deployments the profile is set before the
    process starts, so no explicit call is needed.
    """
    global _DEVICE_PROVIDER_DIAGNOSTICS
    with _VLA_BACKENDS_LOCK:
        _VLA_BACKENDS_CACHE["key"] = None
        _VLA_BACKENDS_CACHE["data"] = None
    _DEVICE_PROVIDER_DIAGNOSTICS = ()


def set_device_provider_registry(registry) -> None:
    """Bind the unified registry selected by the host (tests/future bridge).

    Injection invalidates the merged read cache, so the next
    :func:`vla_backends` call rebuilds its provider rows instead of returning
    a cached pre-injection view.
    """
    global _DEVICE_PROVIDER_REGISTRY
    _DEVICE_PROVIDER_REGISTRY = registry
    refresh_device_providers()


def provider_diagnostics() -> tuple[str, ...]:
    """Provider manifest/selection diagnostics from the last registry read.

    Central inventory can publish this tuple directly: every entry has already
    passed through ``device_providers.public_diagnostics`` (root-stripped,
    control-character-free, length-bounded); call
    ``device_providers.public_diagnostics`` again if raw text from another
    source is mixed in.
    """
    return tuple(_DEVICE_PROVIDER_DIAGNOSTICS)


def provider_inventory_diagnostics() -> tuple[str, ...]:
    """Sanitized provider/conflict diagnostics without warming the cache.

    Inventory is read-only: this recomputes the provider rows against the
    current persistent document but does not merge, write, seed or cache.  It
    exists so a same-id conflict is visible even if no VLA read happened yet.
    """
    entries, diagnostics = _provider_backend_entries()
    if not entries:
        return diagnostics
    document = load_vla_registry_document()
    _options, _by_id, _added, conflicts = _merge_provider_entries(
        entries, document.get("backends") or [])
    return _safe_provider_diagnostics(tuple(diagnostics) + conflicts)


def _device_provider_candidates():
    # Lazy import: data_sources must stay importable in deployments/tests that
    # only put platform/ on sys.path, and plugins.extensions must never acquire
    # an import edge back into the VLA registry.
    try:
        from plugins import device_providers as providers
    except Exception as exc:  # noqa: BLE001 - optional integration
        return (), (f"device provider catalog unavailable: "
                    f"{type(exc).__name__}: {exc}",)
    specs, errors = providers.selected_providers(
        "vla", registry=_DEVICE_PROVIDER_REGISTRY)
    # The historical JSON/builtin source is a candidate in the same flow; it
    # contributes no extra row because the legacy document is already loaded.
    return (specs or (providers.builtin_spec("vla"),)), errors


def _vla_entry_identity(entry: dict) -> str:
    # api_key_set/api_key_tail are presentation fields owned by vla_secrets;
    # they are not part of the backend's effective configuration.
    value = {key: item for key, item in entry.items()
             if key not in {"api_key_set", "api_key_tail"}}
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _provider_backend_entries() -> tuple[tuple[dict, ...], tuple[str, ...]]:
    """Validate selected VLA providers once for merge and ownership checks."""
    specs, errors = _device_provider_candidates()
    diagnostics = list(errors)
    entries: list[dict] = []
    if not specs:
        return (), _safe_provider_diagnostics(diagnostics)
    try:
        from plugins import device_providers as providers
    except Exception:  # pragma: no cover - guarded by _device_provider_candidates
        return (), _safe_provider_diagnostics(diagnostics)
    for spec in specs:
        if spec.source == "builtin":
            continue
        try:
            entry = providers.vla_backend(spec)
            effective = _apply_env_overrides([entry])
            if not effective:
                diagnostics.append(
                    f"vla/{spec.id}: no effective ws:// endpoint "
                    "(missing uri or env_override value)")
                continue
            entries.append(sanitize_vla_backend_entry(effective[0], existing=None))
        except Exception as exc:  # noqa: BLE001 - one bad provider cannot break /config
            diagnostics.append(
                f"vla/{spec.id}: provider rejected: "
                f"{type(exc).__name__}: {exc}")
    return tuple(entries), _safe_provider_diagnostics(diagnostics)


def _provider_owned_backend_ids(document: dict) -> set[str]:
    """IDs that only a trusted provider contributes to the current document.

    A provider that collides with a persisted user row is *ignored* by the
    merge (the user row wins), so it must not lock that row's edit path.  Only
    rows actually contributed by the provider are protected from upsert.
    """
    entries, _diagnostics = _provider_backend_entries()
    persistent_ids = {
        str(item.get("id", "")).strip().lower()
        for item in (document.get("backends") or [])
        if isinstance(item, dict)
    }
    return {
        entry["id"].casefold() for entry in entries
        if entry["id"].casefold() not in persistent_ids
    }


def _merge_provider_entries(entries, options):
    """Merge declarative rows into a copy of the user's option list.

    Returns ``(options, by_id, added, conflicts)``.  The user row always wins a
    same-id conflict; the conflict is a sanitized diagnostic, never a write or
    an implicit migration.
    """
    options = list(options)
    by_id = {str(item.get("id", "")).strip().lower(): item
             for item in options if isinstance(item, dict)}
    added = False
    conflicts = []
    for entry in entries:
        key = entry["id"].casefold()
        existing = by_id.get(key)
        if existing is not None:
            existing_identity = _vla_entry_identity(existing)
            try:
                existing_identity = _vla_entry_identity(
                    sanitize_vla_backend_entry(existing, existing=None))
            except Exception:  # a legacy invalid row is still a conflict
                pass
            if existing_identity == _vla_entry_identity(entry):
                continue
            conflicts.append(
                f"vla/{entry['id']}: conflicts with existing backend; "
                "provider ignored")
            continue
        options.append(entry)
        by_id[key] = entry
        added = True
    return options, by_id, added, tuple(conflicts)


def _merge_device_providers(data: dict, *, configured_default=None) -> dict:
    """Append selected trusted providers without touching persistent config.

    Providers are in-memory candidates only.  A same-id entry is accepted only
    when its effective configuration is identical; a different entry is
    rejected with a diagnostic (the user's JSON/YAML always wins).  Nothing
    here writes a registry document, so provider selection is never a data
    migration.
    """
    global _DEVICE_PROVIDER_DIAGNOSTICS
    entries, diagnostics = _provider_backend_entries()
    if not entries:
        _DEVICE_PROVIDER_DIAGNOSTICS = diagnostics
        return data
    persistent_options = list(data.get("options") or [])
    options, by_id, added, conflicts = _merge_provider_entries(
        entries, persistent_options)
    _DEVICE_PROVIDER_DIAGNOSTICS = _safe_provider_diagnostics(
        tuple(diagnostics) + conflicts)
    if not added:
        return data
    # A provider row must never win the implicit sorted-id fallback.  Only an
    # explicit registry default or VLA_BACKEND may name it; otherwise resolve
    # the default against the user's persistent rows exactly as before.
    requested = (os.environ.get("VLA_BACKEND")
                 or str(configured_default or data.get("default") or "")
                 ).strip().lower()
    default = (requested if requested in by_id else
               _default_vla_backend_id(
                   persistent_options,
                   str(configured_default or data.get("default") or "")))
    return {
        "default": default,
        "options": options,
        "by_id": by_id,
    }


_ACTION_CONTRACT_DISCOVERY = None


def set_action_contract_discovery(discovery):
    global _ACTION_CONTRACT_DISCOVERY
    _ACTION_CONTRACT_DISCOVERY = discovery


def vla_backends() -> dict:
    registry = _configured_vla_backends()
    discovery = _ACTION_CONTRACT_DISCOVERY
    return discovery.enrich(registry) if discovery is not None else registry


def _configured_vla_backends() -> dict:
    """Return {"default": id, "options": [...], "by_id": {...}}, mtime-cached."""
    # 注意：VLA_BACKENDS_PATH 等常量必须是本模块全局的裸名查找——测试与运维
    # 通过重绑 vla_registry.VLA_BACKENDS_PATH 注入隔离路径，函数体在调用时
    # 才解析模块全局，重绑即时生效。
    candidate_paths = []
    if VLA_BACKENDS_PATH:
        candidate_paths.append(VLA_BACKENDS_PATH)
    candidate_paths += [VLA_BACKENDS_VOLUME_PATH, VLA_BACKENDS_BAKED_PATH]

    # Seed the persistent volume from the baked-in default on first boot so
    # operators can edit vla_backends.json on the robot host right away.
    if not VLA_BACKENDS_PATH:
        try:
            os.stat(VLA_BACKENDS_VOLUME_PATH)
        except OSError:
            try:
                shutil.copyfile(
                    VLA_BACKENDS_BAKED_PATH, VLA_BACKENDS_VOLUME_PATH
                )
            except OSError:
                pass

    provider_token = _provider_cache_token()
    with _VLA_BACKENDS_LOCK:
        for path in candidate_paths:
            try:
                stat = os.stat(path)
                cache_key = (stat.st_mtime_ns, stat.st_size, provider_token)
            except OSError:
                continue
            # An empty registry is a valid, authoritative configuration.  Do
            # not use truthiness here: caching ``{"options": []}`` as a miss
            # would make every request fall through to a baked/builtin entry
            # and resurrect a phantom default.
            if (_VLA_BACKENDS_CACHE["key"] == cache_key
                    and _VLA_BACKENDS_CACHE["data"] is not None):
                return _VLA_BACKENDS_CACHE["data"]
            value = read_vla_backends_file(path)
            if value is None:
                continue
            configured_default = str(value.get("default") or "")
            normalized = _normalize_registry_document(value)
            if normalized is None:
                continue
            backends = _apply_env_overrides(normalized.get("backends", []))
            # A valid file with zero effective entries is deliberately
            # authoritative.  Falling through to the baked file here is what
            # made an explicitly empty registry appear to have a default.
            data = {
                "default": _default_vla_backend_id(
                    backends, str(normalized.get("default", ""))
                ),
                "options": backends,
                "by_id": {
                    str(item["id"]).strip().lower(): item for item in backends
                },
            }
            data = _merge_device_providers(
                data, configured_default=configured_default)
            _VLA_BACKENDS_CACHE["key"] = cache_key
            _VLA_BACKENDS_CACHE["data"] = data
            return data

        backends = _apply_env_overrides(builtin_vla_backends())
        data = {
            "default": _default_vla_backend_id(backends, "default-vla"),
            "options": backends,
            "by_id": {str(item["id"]).strip().lower(): item for item in backends},
        }
        data = _merge_device_providers(data)
        _VLA_BACKENDS_CACHE["key"] = None
        _VLA_BACKENDS_CACHE["data"] = data
        return data


# ---------------------------------------------------------------------------
# VLA 后端注册表：WebUI 保存/删除/测试连接（registry v2）
#
# 读写模型：GET /config 照旧读（mtime 缓存）；POST /vla/backends[...] 写回同一份
# 可被读到的文件（VLA_BACKENDS_PATH > 持久卷 > 仓库默认），原子落盘并使缓存失效，
# 下一个 /config 即反映改动 —— 与「运维手改 json」等价，只是多了一层校验。
VLA_BACKEND_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,63}$")
#: 注册表接受的 transport。两个并存，条目里选一个：
#:   harrix-msgpack —— 旧直连服务（每台机自己部署模型、自己 ws 直连）；
#:   wallx-unified  —— 统一模型服务（WebSocket + msgpack，带 metadata/usage/RTC，
#:                     契约见 cerebellum_robot/vla_unified.py）。
VLA_KNOWN_TRANSPORTS = ("harrix-msgpack", "wallx-unified", "wallx-public-v2", "openpi-msgpack", "openpi-joint14")

#: 走统一服务契约的 transport（观测编码/回包解码都不同，其余走 harrix 默认形状）。
VLA_UNIFIED_TRANSPORTS = ("wallx-unified",)


def vla_backends_write_path() -> str:
    """Where registry writes go — the first writable candidate in read order."""
    if VLA_BACKENDS_PATH:
        return VLA_BACKENDS_PATH
    volume_dir = os.path.dirname(VLA_BACKENDS_VOLUME_PATH)
    if os.path.isdir(volume_dir) or os.path.exists(VLA_BACKENDS_VOLUME_PATH):
        return VLA_BACKENDS_VOLUME_PATH
    return VLA_BACKENDS_BAKED_PATH


def load_vla_registry_document() -> dict:
    """The full registry document (version/default/backends) being served now."""
    with _VLA_BACKENDS_LOCK:
        for path in (
            [VLA_BACKENDS_PATH] if VLA_BACKENDS_PATH else []
        ) + [VLA_BACKENDS_VOLUME_PATH, VLA_BACKENDS_BAKED_PATH]:
            value = read_vla_backends_file(path)
            if value is not None:
                normalized = _normalize_registry_document(value)
                if normalized is not None:
                    return normalized
    # Apply the same URI/ID filtering as the normal read path before resolving
    # the fallback default; an empty or malformed env override must not make a
    # synthetic ``default-vla`` appear in the document view.
    fallback = _apply_env_overrides(builtin_vla_backends())
    return {
        "version": 1,
        "default": _default_vla_backend_id(fallback, "default-vla"),
        "backends": fallback,
    }


def write_vla_registry_document(document: dict) -> None:
    normalized = _normalize_registry_document(document)
    if normalized is None:
        raise ValueError("注册表文档必须包含 backends 数组")
    document = normalized
    path = vla_backends_write_path()
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    # 原子写原语收敛到 json_store（参数与旧内联块逐字一致：ensure_ascii=False、
    # indent=2、末尾换行、无 fsync）；写完照旧清 registry 读缓存。
    json_store.write_json(path, document)
    with _VLA_BACKENDS_LOCK:
        _VLA_BACKENDS_CACHE["key"] = None
        _VLA_BACKENDS_CACHE["data"] = None


# Deep validation imports cerebellum_robot's single source of truth. Candidate
# roots: the container layout (/opt/xr-cerebellum/robot/src next to the platform
# dir) and a full-repo checkout (cerebellum/robot/src next to this module).
_VLA_PROFILE_VALIDATOR = None
_VLA_PROFILE_VALIDATOR_FAILED = False


def _vla_profile_validator():
    global _VLA_PROFILE_VALIDATOR, _VLA_PROFILE_VALIDATOR_FAILED
    if _VLA_PROFILE_VALIDATOR is not None:
        return _VLA_PROFILE_VALIDATOR
    if _VLA_PROFILE_VALIDATOR_FAILED:
        return None
    candidates = [
        os.path.join(os.path.dirname(_PLATFORM_DIR), "robot", "src"),
        os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "..", "robot", "src"
        ),
        "/opt/xr-cerebellum/robot/src",
    ]
    for candidate in candidates:
        if not os.path.isdir(candidate):
            continue
        if candidate not in sys.path:
            sys.path.insert(0, candidate)
        try:
            from cerebellum_robot.vla_profile import (  # type: ignore
                BUILTIN_PRESETS,
                resolve_profile,
            )

            _VLA_PROFILE_VALIDATOR = (resolve_profile, tuple(BUILTIN_PRESETS))
            return _VLA_PROFILE_VALIDATOR
        except ImportError:
            continue
    _VLA_PROFILE_VALIDATOR_FAILED = True
    return None


# 预设名副本：当 cerebellum_robot 不可导入时，结构校验也知道合法预设（保持与
# vla_profile.BUILTIN_PRESETS 同步；深度校验可用时以它为准）。
VLA_KNOWN_PRESETS = ("wallx-dual-arm",)


def _metadata_text(value, field: str, *, limit: int) -> str:
    """Validate one human-readable metadata field.

    Metadata is intentionally stricter than the registry's forward-compatible
    tuning fields: silently stringifying an object here tends to leak a pasted
    prompt into every card.  Empty strings are valid *clear* operations and are
    represented by the caller as an omitted field.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    text = value.strip()
    if len(text) > limit:
        raise ValueError(f"{field} 过长（≤{limit} 字符）")
    return text


def _metadata_version(value) -> str:
    """Normalize a backend version/build label to a bounded string."""
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("version 必须是字符串或数字")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("version 必须是有限值")
    text = str(value).strip()
    if len(text) > VLA_METADATA_VERSION_MAX:
        raise ValueError(
            f"version 过长（≤{VLA_METADATA_VERSION_MAX} 字符）"
        )
    return text


def _metadata_capabilities(value):
    """Validate/normalize the JSON capability manifest accepted by the API.

    A short string list is the common form (``[\"rtc\", \"dual-arm\"]``),
    while a JSON object is useful for structured declarations such as
    ``{\"views\": [\"front\"], \"max_horizon\": 32}``.  We retain the
    structure but bound both the number of keys/items and serialized size.
    """
    if value is None:
        return None
    if isinstance(value, list):
        if len(value) > VLA_METADATA_CAPABILITIES_MAX_ITEMS:
            raise ValueError(
                "capabilities 条目过多 "
                f"（≤{VLA_METADATA_CAPABILITIES_MAX_ITEMS} 项）"
            )
        result = []
        seen = set()
        for index, item in enumerate(value):
            if not isinstance(item, str):
                raise ValueError(f"capabilities[{index}] 必须是字符串")
            text = item.strip()
            if not text:
                raise ValueError(f"capabilities[{index}] 不能为空")
            if len(text) > VLA_METADATA_CAPABILITY_MAX:
                raise ValueError(
                    f"capabilities[{index}] 过长（≤{VLA_METADATA_CAPABILITY_MAX} 字符）"
                )
            if text not in seen:
                seen.add(text)
                result.append(text)
        if not result:
            return None
        candidate = result
    elif isinstance(value, dict):
        if len(value) > VLA_METADATA_CAPABILITIES_MAX_ITEMS:
            raise ValueError(
                "capabilities 键过多 "
                f"（≤{VLA_METADATA_CAPABILITIES_MAX_ITEMS} 个）"
            )
        candidate = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("capabilities 对象的键必须是字符串")
            clean_key = key.strip()
            if not clean_key:
                raise ValueError("capabilities 对象的键不能为空")
            if len(clean_key) > VLA_METADATA_CAPABILITY_MAX:
                raise ValueError(
                    "capabilities 对象的键过长 "
                    f"（≤{VLA_METADATA_CAPABILITY_MAX} 字符）"
                )
            candidate[clean_key] = copy.deepcopy(item)
        if not candidate:
            return None
    else:
        raise ValueError("capabilities 必须是字符串数组或 JSON 对象")

    try:
        encoded = json.dumps(
            candidate, ensure_ascii=False, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError("capabilities 必须是有限且可序列化的 JSON") from exc
    if len(encoded) > VLA_METADATA_CAPABILITIES_MAX_BYTES:
        raise ValueError(
            "capabilities 过大 "
            f"（≤{VLA_METADATA_CAPABILITIES_MAX_BYTES} 字节）"
        )
    return candidate


def validate_vla_profile_document(value) -> None:
    """Validate a preset/profile document: cerebellum_robot deep validation
    when importable (robot container / full checkout), else a structural copy
    of the same constraints so the WebUI fails obvious errors at save time —
    not at run time."""
    validator = _vla_profile_validator()
    if validator is not None:
        resolve_profile, _ = validator
        try:
            resolve_profile(value)
            return
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
    if not isinstance(value, dict):
        raise ValueError("profile 文档必须是 JSON 对象（{\"preset\"?, \"profile\"?}）")
    preset = value.get("preset")
    if preset is not None:
        if not isinstance(preset, str) or not preset.strip():
            raise ValueError("preset 必须是非空字符串")
        if preset.strip() not in VLA_KNOWN_PRESETS:
            raise ValueError(
                f"未知 preset：{preset}；可选：{', '.join(VLA_KNOWN_PRESETS)}"
            )
    profile = value.get("profile")
    if profile is None:
        return
    if not isinstance(profile, dict):
        raise ValueError("profile 必须是 JSON 对象")
    unknown = set(profile) - {
        "state", "views", "task_first_frame", "instruction", "response", "pose_reference", "gripper_convention", "gripper_calibration"
    }
    if unknown:
        raise ValueError(f"profile 含未知字段：{', '.join(sorted(unknown))}")
    if profile.get('pose_reference', 'native') not in ('native', 'init_ee_pose'):
        raise ValueError('profile.pose_reference must be native or init_ee_pose')
    if profile.get('gripper_convention') not in (None, 'native', 'normalized_01'):
        raise ValueError('profile.gripper_convention must be native or normalized_01')
    if profile.get('pose_reference') == 'init_ee_pose' and profile.get('gripper_convention') is None:
        raise ValueError('init_ee_pose requires an explicit gripper_convention')
    if profile.get('pose_reference', 'native') == 'native' and profile.get('gripper_convention') is not None:
        raise ValueError('explicit gripper_convention currently requires init_ee_pose')
    calibration = profile.get('gripper_calibration')
    if calibration is not None:
        if profile.get('gripper_convention') != 'native':
            raise ValueError('gripper_calibration requires native model grippers')
        if not isinstance(calibration, dict) or calibration.get('encoding') != 'linear_opening' \
                or calibration.get('direction') != 'positive_opens' \
                or not isinstance(calibration.get('arms'), list) or len(calibration['arms']) != 2:
            raise ValueError('gripper_calibration requires linear positive opening and two arms')
        for arm in calibration['arms']:
            if not isinstance(arm, dict) or not all(isinstance(arm.get(k), (int, float))
                    and not isinstance(arm.get(k), bool) and math.isfinite(arm[k]) for k in ('closed', 'open')) \
                    or arm['open'] <= arm['closed']:
                raise ValueError('gripper_calibration arms require finite closed < open')
    elif profile.get('gripper_convention') == 'native':
        raise ValueError('native model gripper requires explicit gripper_calibration')
    for section in ("state", "instruction", "response"):
        if section in profile and not isinstance(profile[section], dict):
            raise ValueError(f"profile.{section} 必须是对象")
    state = profile.get("state") or {}
    if "pose" in state and state["pose"] not in ("euler_xyz", "quat_xyzw"):
        raise ValueError("profile.state.pose 必须是 euler_xyz 或 quat_xyzw")
    if "layout" in (profile.get("response") or {}) and \
            profile["response"]["layout"] != "dual_7":
        raise ValueError("profile.response.layout 当前只支持 dual_7")
    first_frame = profile.get("task_first_frame")
    if first_frame is not None and not (
        isinstance(first_frame, (dict, bool))
    ):
        raise ValueError("profile.task_first_frame 必须是对象或布尔值")
    first_frame_enabled = (
        bool(first_frame.get("enabled", True)) if isinstance(first_frame, dict)
        else bool(first_frame)
    )
    if "views" in profile:
        views = profile["views"]
        if not isinstance(views, list):
            raise ValueError("profile.views 必须是数组")
        for index, view in enumerate(views):
            if not isinstance(view, dict) or not str(view.get("key") or "").strip() \
                    or not str(view.get("source") or "").strip():
                raise ValueError(f"profile.views[{index}] 需要非空 key 和 source")
        keys = [str(view["key"]).strip() for view in views]
        if len(keys) != len(set(keys)):
            raise ValueError("profile.views 存在重复 key")
        if not views and not first_frame_enabled:
            raise ValueError(
                "profile.views 为空：至少勾选一路相机，或启用任务首帧"
            )


def sanitize_vla_backend_entry(body: dict, *, existing: dict | None) -> dict:
    """Validate + normalize one registry entry from POST /vla/backends.

    ``existing`` (when the id already exists) supplies values for omitted
    fields — the WebUI upsert is a merge, not a replace-everything.
    """
    base = dict(existing or {})
    entry = {**base, **{k: v for k, v in body.items() if v is not None}}

    entry_id = str(entry.get("id") or "").strip().lower()
    if not entry_id:
        # Mint from the label when the caller left it empty (new custom entry).
        seed = re.sub(r"[^a-z0-9]+", "-", str(entry.get("label") or "").lower()).strip("-")
        entry_id = seed or f"vla-{uuid.uuid4().hex[:8]}"
    if not VLA_BACKEND_ID_RE.match(entry_id):
        raise ValueError("id 只允许小写字母数字开头 + _ -（≤64 字符）")
    entry["id"] = entry_id

    label = str(entry.get("label") or "").strip()
    if not label:
        raise ValueError("label（显示名）不能为空")
    if len(label) > 120:
        raise ValueError("label 过长（≤120 字符）")
    entry["label"] = label

    # Human-authored endpoint metadata.  ``notes`` is the canonical v2 field;
    # ``note`` is accepted as a one-way compatibility alias for registries
    # written by the first WebUI build.  Empty values clear a previous value in
    # the merge-style upsert.  Keep these fields bounded independently from the
    # open-ended transport/profile extension keys.
    if "notes" in entry or "note" in entry:
        raw_notes = entry.get("notes") if "notes" in entry else entry.get("note")
        notes = _metadata_text(
            raw_notes, "notes", limit=VLA_METADATA_TEXT_MAX
        )
        entry.pop("note", None)
        if notes:
            entry["notes"] = notes
        else:
            entry.pop("notes", None)

    if "description" in entry:
        description = _metadata_text(
            entry.get("description"), "description",
            limit=VLA_METADATA_TEXT_MAX,
        )
        if description:
            entry["description"] = description
        else:
            entry.pop("description", None)

    if "version" in entry:
        version = _metadata_version(entry.get("version"))
        if version:
            entry["version"] = version
        else:
            entry.pop("version", None)

    if "capabilities" in entry:
        capabilities = _metadata_capabilities(entry.get("capabilities"))
        if capabilities is None:
            entry.pop("capabilities", None)
        else:
            entry["capabilities"] = capabilities

    if "model_family" in entry:
        entry["model_family"] = _metadata_text(entry["model_family"], "model_family", limit=64)
    uri = str(entry.get("uri") or "").strip()
    parsed = urlparse(uri)
    if parsed.scheme not in {"ws", "wss"} or not parsed.netloc:
        raise ValueError("uri 必须是 ws:// 或 wss:// 的推理端点")
    entry["uri"] = uri

    transport = str(entry.get("transport") or "harrix-msgpack").strip()
    if transport not in VLA_KNOWN_TRANSPORTS:
        raise ValueError(
            f"未知 transport：{transport}；当前支持：{', '.join(VLA_KNOWN_TRANSPORTS)}"
        )
    entry["transport"] = transport
    if transport == "wallx-public-v2":
        _vla_profile_validator()
        from cerebellum_robot.action_public import embodiment_name, request_options
        entry.update(request_options(entry))
        value=entry.get("embodiment", "auto")
        entry["embodiment"] = "auto" if value=="auto" else embodiment_name(value)
        if entry.get("skip_first_step"):
            raise ValueError("public_v2 retains all 32 future rows")
        entry.update(rtc=True, skip_first_step=False, action_horizon=32,
                     image_passing_mode="jpeg_bytes", model_control_hz=1 / 0.0337)
    entry["image_passing_mode"] = str(
        entry.get("image_passing_mode") or "base64"
    ).strip()

    for key in ("env_override", "preset"):
        value = str(entry.get(key) or "").strip()
        if value:
            entry[key] = value
        else:
            entry.pop(key, None)
    if "profile" in entry and entry["profile"] in ({}, None):
        entry.pop("profile", None)

    if entry.get("preset") or entry.get("profile"):
        validate_vla_profile_document(
            {
                **({"preset": entry["preset"]} if entry.get("preset") else {}),
                **({"profile": entry["profile"]} if entry.get("profile") else {}),
            }
        )

    if transport == "wallx-public-v2":
        from cerebellum_robot.vla_profile import resolve_profile
        spec = resolve_profile({"profile": entry.get("profile") or {}})
        if (spec["state"]["pose"] != "euler_xyz" or spec["pose_reference"] != "native"
                or spec["task_first_frame"]["enabled"]
                or spec["views"] != resolve_profile(None)["views"]):
            raise ValueError("public_v2 requires native XYZ RPY and the three canonical JPEG views")
    for flag in ("rtc", "skip_first_step"):
        if flag in entry and entry[flag] is not None:
            entry[flag] = bool(entry[flag])
    if "action_horizon" in entry and entry["action_horizon"] is not None:
        try:
            horizon = int(entry["action_horizon"])
        except (TypeError, ValueError) as exc:
            raise ValueError("action_horizon 必须是整数") from exc
        if not 1 <= horizon <= 1024:
            raise ValueError("action_horizon 必须在 [1, 1024]")
        entry["action_horizon"] = horizon
    return entry


def upsert_vla_backend(body: dict) -> dict:
    if not isinstance(body, dict):
        raise ValueError("请求体必须是 JSON 对象")
    create_only = body.get("create_only", False)
    if not isinstance(create_only, bool):
        raise ValueError("create_only 必须是布尔值")
    body = {key: value for key, value in body.items() if key != "create_only"}
    entry_id = str(body.get("id") or "").strip().lower()
    document = load_vla_registry_document()
    # A conflicting persisted user row always wins over the provider in the
    # read path, so it must stay editable.  Only IDs the provider actually
    # contributes are protected; the same check is repeated after sanitizing
    # because an omitted id is minted from the label.
    provider_ids = _provider_owned_backend_ids(document)
    if entry_id and entry_id in provider_ids:
        raise ValueError(
            f"后端 {entry_id} 由可信 provider 提供，不能在注册表中覆盖；"
            "端点请修改 provider 清单或统一 profile，"
            "密钥请使用 vla_secrets.json 或 VLA_API_KEY")
    backends = list(document.get("backends") or [])
    existing = None
    for item in backends:
        if str(item.get("id", "")).strip().lower() == entry_id:
            existing = item
            break
    entry = sanitize_vla_backend_entry(body, existing=existing)
    if create_only and any(
        str(item.get("id") or "").strip().lower() == entry["id"]
        or str(item.get("label") or "").strip() == entry["label"]
        for item in backends
    ):
        raise ValueError(f"显示名「{entry['label']}」已被使用，请换一个显示名")
    if entry["id"] in provider_ids:
        # No explicit id: sanitize minted one from the label.  Re-check after
        # minting so a POST without an id cannot shadow a provider-owned row.
        raise ValueError(
            f"后端 {entry['id']} 由可信 provider 提供，不能在注册表中覆盖；"
            "端点请修改 provider 清单或统一 profile，"
            "密钥请使用 vla_secrets.json 或 VLA_API_KEY")
    # 密钥走机密侧文件，**绝不进注册表**：这里把 api_key 从条目里摘掉，
    # 落盘前只留「已设置 + 尾号」两个展示字段。传空串 = 删除该后端的密钥。
    api_key = body.get("api_key")
    entry.pop("api_key", None)
    import data_sources.vla_secrets as vla_secrets
    existing=existing or next((item for item in backends if item.get("id")==entry["id"]),None)
    if api_key is None:
        same_destination=existing and str(existing.get("uri") or "").strip()==entry["uri"]
        own=vla_secrets.api_key_for(entry["id"],uri=entry["uri"]) if same_destination else ""
        if not own:
            api_key=endpoint_api_key(entry["uri"],entry["transport"],str(entry.get("model_family") or ""),
                options=[item for item in backends if item.get("id")!=entry["id"]])
    if api_key is not None:
        vla_secrets.set_api_key(entry["id"],str(api_key),uri=entry["uri"])
    entry.pop("api_key_set", None)
    entry.pop("api_key_tail", None)
    entry.update(vla_secrets.public_view(entry["id"]))
    replaced = False
    for index, item in enumerate(backends):
        if str(item.get("id", "")).strip().lower() == entry["id"]:
            backends[index] = entry
            replaced = True
            break
    if not replaced:
        backends.append(entry)
    document["backends"] = backends
    document["version"] = 2
    if not str(document.get("default") or "").strip():
        document["default"] = entry["id"]
    write_vla_registry_document(document)
    return entry


def delete_vla_backend(entry_id: str, active_backend: str = "") -> dict:
    """删除注册表条目；active_backend 由调用方即时注入（server 读 _active）。

    迁移注记：原实现直接读 server._active["vla_backend"]；注册表模块不持有
    任务运行态，改为参数传入——调用点（/vla/backends/delete 端点与测试）按
    「str(_active.get("vla_backend") or "")」的原样取值传入，判定时机与
    归一化（strip+lower 在本函数内完成）与迁移前逐字一致。
    """
    entry_id = str(entry_id or "").strip().lower()
    if not entry_id:
        raise ValueError("id 不能为空")
    active_backend = str(active_backend or "").strip().lower()
    if active_backend and active_backend == entry_id:
        raise ValueError("该后端正在运行中的任务使用，不能删除")
    document = load_vla_registry_document()
    backends = list(document.get("backends") or [])
    remaining = [
        item
        for item in backends
        if str(item.get("id", "")).strip().lower() != entry_id
    ]
    if len(remaining) == len(backends):
        raise ValueError(f"注册表中不存在后端：{entry_id}")
    if not remaining:
        raise ValueError("至少保留一个 VLA 后端")
    document["backends"] = remaining
    document["version"] = 2
    if str(document.get("default") or "").strip().lower() == entry_id:
        document["default"] = str(remaining[0].get("id") or "")
    write_vla_registry_document(document)
    import data_sources.vla_secrets as vla_secrets
    vla_secrets.delete_api_key(entry_id)   # 删条目就连密钥一起清，不留孤儿密钥
    remaining.sort(key=lambda item: str(item.get("id") or ""))
    return {"deleted": entry_id, "default": document["default"]}


def _finite_float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _probe_observation(profile=None) -> tuple[dict, str | None]:
    """构造与生产同构的合成观测（三路 ~95KB 负载）。

    ``profile=None`` 用 wallx-dual-arm 默认（历史行为）；带 profile（WebUI
    「测试连接」把当前草稿传上来）时按该 profile 的键名/视图/指令字段构造
    ——探针测的是**用户当前这套配置**，服务端接不接受一目了然，而不是拿一套
    内置假想配置测连通。返回 (observation, unavailable_reason)：推理探针是
    「测试连接」的增强层，缺依赖（cerebellum_robot / Pillow 不在本机上）时
    返回原因而不是失败——握手结论不受观测构造影响。
    """
    # cerebellum_robot 不在默认 sys.path（容器形态）：_vla_profile_validator
    # 的候选根发现逻辑会顺手把 robot/src 插进 sys.path，复用同一条链路。
    _vla_profile_validator()
    try:
        from cerebellum_robot.vla import (  # type: ignore
            FIRST_FRAME_SOURCE,
            build_observation,
            resolve_profile,
        )
    except ImportError:
        return {}, "本机缺少 cerebellum_robot，推理探针不可用"
    try:
        from PIL import Image, ImageDraw  # type: ignore
    except ImportError:
        return {}, "本机缺少 Pillow，推理探针不可用"

    width, height = 640, 480
    image = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(image)
    for y in range(height):
        draw.line([(0, y), (width, y)],
                  fill=(30 + (y // 4) % 200, 60 + (y // 6) % 150, 90))
    for i in range(40):
        x, y = (i * 97) % width, (i * 57) % height
        draw.rectangle([x, y, x + 40, y + 30],
                       fill=((i * 37) % 255, (i * 91) % 255, (i * 53) % 255))

    # 按草稿 profile 解析后的键名合成状态/视图——探针载荷的键与服务端期望
    # 对得上，才能证明「当前配置」可用。
    resolved = resolve_profile(profile)
    state_spec = resolved["state"]
    view_specs = list(resolved["views"])
    first = resolved["task_first_frame"]
    if first.get("enabled"):
        view_specs = view_specs + [
            {"key": first["key"], "source": FIRST_FRAME_SOURCE}]
    views: dict[str, Any] = {}
    for spec in view_specs:
        views[spec["source"]] = image
    # 7 维 = xyz + rpy + 夹爪；8 维 = xyz + 四元数 xyzw + 夹爪（quat 归一）。
    if str(state_spec.get("pose") or "euler_xyz") == "quat_xyzw":
        left = [0.30, 0.15, 0.20, 0.0, 0.0, 0.0, 1.0, 0.05]
        right = [0.30, -0.15, 0.20, 0.0, 0.0, 0.0, 1.0, 0.05]
    else:
        left = [0.30, 0.15, 0.20, 0.0, 0.0, 0.0, 0.05]
        right = [0.30, -0.15, 0.20, 0.0, 0.0, 0.0, 0.05]
    state = {state_spec["left_key"]: left, state_spec["right_key"]: right}
    if resolved['pose_reference'] == 'init_ee_pose':
        # This connection-test payload is explicitly synthetic, not a native
        # observation or device acceptance. Exercise the same profile encoder.
        state = {side: dict(end_pose=[0, 0, 0, 0, 0, 0, 1], gripper=.05,
                    policy_state=[.30, y, .20, 0, 0, 0, .05],
                    policy_pose_reference='init_ee_pose', gripper_native=.05,
                    gripper_unit='normalized_0_1')
                 for side, y in (('left', .15), ('right', -.15))}
    try:
        observation, _view_info, _normalized = build_observation(
            profile,
            state=state,
            views=views,
            instruction="测试连接：推理/网络延迟拆分探针",
            task="",
            prompt_variant="instruction_only",
            image_quality=90,
        )
    except Exception as exc:  # 观测构造失败不拖垮握手结论
        return {}, (
            f"当前配置无法构造观测（{type(exc).__name__}: {exc}）——"
            "请检查相机勾选/键名/首帧设置"
        )
    return observation, None


def _probe_missing_key(error_text: str) -> str | None:
    """把 harrix 服务端「缺键」错误翻成键名。

    服务端对缺字段的报错形态是 ``"'instruction'"`` / ``"'camera_front'"``
    （键名被包在引号里抛 KeyError）——原样展示用户看不懂；这里提取键名，
    探针回包据此给出「该把哪个键改成什么」的可操作提示。
    """
    text = str(error_text).strip()
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1]
    return None


_RTC_OBJECT_KEYS = ("rtc_mode", "protocol", "max_inference_delay", "version")


def _capability_tokens(value: object) -> set[str]:
    if isinstance(value, str):
        return {token for token in re.split(r"[^A-Za-z0-9_-]+", value) if token}
    if isinstance(value, (list, tuple, set)):
        return {str(item).strip() for item in value if str(item).strip()}
    return set()


def _rtc_declared(metadata: object) -> bool:
    """True only when the handshake itself says this server speaks RTC.

    Accepted shapes: ``rtc: true``, ``capabilities`` containing ``rtc``, a
    ``rtc`` object that names the protocol (current Wall-X serving), or
    ``cb_rtc.enabled: true``. A bare ``{model, env}`` handshake stays false.
    A false flag or an object that sets ``enabled: false`` is an explicit opt-out.
    """
    if not isinstance(metadata, dict):
        return False
    rtc = metadata.get("rtc")
    if isinstance(rtc, bool):
        return rtc
    if isinstance(rtc, dict):
        if rtc.get("enabled") is False:
            return False
        if any(key in rtc for key in _RTC_OBJECT_KEYS):
            return True
    cb_rtc = metadata.get("cb_rtc")
    if isinstance(cb_rtc, dict) and cb_rtc.get("enabled") is True:
        return True
    return "rtc" in _capability_tokens(metadata.get("capabilities"))


def probe_vla_request(req, *, probe):
    """Use the same profile validation and endpoint-bound credentials on HTTP and MCP."""
    if not isinstance(req, dict):
        raise ValueError("探测需要 JSON 对象")
    profile = req.get("profile")
    if profile is not None:
        if not isinstance(profile, dict):
            raise ValueError("profile 必须是 JSON 对象")
        validate_vla_profile_document({"profile": profile})
    api_key = probe_api_key(req)
    result = probe(
        req.get("uri"), str(req.get("transport") or "harrix-msgpack"),
        timeout_s=min(float(req.get("timeout_s") or 5.0), 15.0),
        probe_inference=bool(req.get("probe_inference", True)),
        profile=profile, skip_first_step=bool(req.get("skip_first_step", True)),
        api_key=api_key, embodiment=str(req.get("embodiment") or "quanta_x1_pro/gripper-g"),
    )
    if api_key and isinstance(result.get("error"), str):
        result = {**result, "error": result["error"].replace(api_key, "[redacted]")}
    return result


def probe_vla_endpoint(
    uri: str,
    transport: str,
    timeout_s: float = 5.0,
    probe_inference: bool = True,
    profile: dict | None = None,
    skip_first_step: bool = True,
    api_key: str = "",
    embodiment: str = "quanta_x1_pro/gripper-g",
) -> dict:
    """Connectivity probe for the WebUI「测试连接」button.

    Layer 1: TCP reachability. Layer 2 (harrix-msgpack): full WebSocket
    handshake and first-message metadata read — the harrix server speaks
    first, so no inference payload is needed to learn the model/horizon.
    Layer 3 (可选推理探针，probe_inference=True 时在同一条连接上追加)：
    发一拍合成观测的真实推理，用服务端自报的 server_timing.infer_ms 把
    客户端往返拆成「服务端推理 + 网络开销」——延迟归因从此不用猜
    （服务端不报分段时 server_infer_ms/network_ms 为 None，不发明数据）。

    ``profile``（2026-09-18，WebUI 把当前草稿传上来）：推理探针按**用户当前
    这套配置**构造观测（键名/视图/首帧/指令字段），回包也用生产解析器按该
    profile 校验——「测试连接」从测连通变成**测配置**：服务端拒绝会在
    ``inference.error`` 带出服务端的原始报错（缺键错误附 ``server_missing_key``），
    回包结构与 profile 不符会给出生产路径同款校验错误。``skip_first_step``
    与注册表条目同义（首帧是姿态回显时丢弃，action_count 计可执行步数）。
    ``rtc_supported``：握手元数据显式声明才为 True。认 ``rtc: true``、
    ``capabilities`` 含 ``rtc``、带协议字段的 ``rtc`` 对象，以及
    ``cb_rtc.enabled: true``。只有 ``{model, env}``、没有这些字段时保持
    False。
    """
    uri = str(uri or "").strip()
    parsed = urlparse(uri)
    if parsed.scheme not in {"ws", "wss"} or not parsed.netloc:
        raise ValueError("uri 必须是 ws:// 或 wss:// 的推理端点")
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)

    result: dict = {"ok": False, "uri": uri, "transport": transport}
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=min(timeout_s, 5.0)):
            pass
    except OSError as exc:
        result["tcp"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        result["error"] = f"TCP 不可达 {host}:{port}（{exc}）"
        return result
    tcp_ms = (time.perf_counter() - started) * 1000.0
    result["tcp"] = {"ok": True, "latency_ms": round(tcp_ms, 1)}
    if transport == "auto":
        return _probe_auto_action(result, uri, api_key, embodiment, timeout_s=timeout_s)
    if transport == "wallx-public-v2":
        return _probe_public_action(result, uri, timeout_s, probe_inference, api_key, embodiment)
    if transport not in ("harrix-msgpack",) + VLA_UNIFIED_TRANSPORTS:
        result["ok"] = True
        result["note"] = f"transport {transport} 无握手探针，仅做了 TCP 检查"
        return result

    # 统一模型服务（wallx-unified）与 harrix 的服务端行为一致：连上先发一帧
    # metadata，之后每轮一问一答。所以握手/元数据两层代码可以直接复用；
    # 差异只在观测编码与回包解码（见 cerebellum_robot/vla_unified.py）。
    unified = transport in VLA_UNIFIED_TRANSPORTS

    try:
        import asyncio  # noqa: F401 — local import keeps server startup light

        import msgpack  # type: ignore
        import websockets  # type: ignore
    except ImportError:
        result["ok"] = True
        result["note"] = "本机缺少 websockets/msgpack，仅做了 TCP 检查"
        return result

    # 推理探针的预算独立于握手（慢链路下一拍往返可能要几秒到几十秒）。
    infer_budget_s = min(30.0, max(10.0, float(timeout_s)))
    observation, unavailable = ({}, None)
    if probe_inference:
        observation, unavailable = _probe_observation(profile)

    handshake: dict = {"ok": False}
    started = time.perf_counter()
    try:
        async def _probe():
            # 鉴权：统一服务（maas-api）要 Bearer；没带就是 401。
            _probe_key = str(api_key or "").strip()
            _headers = ({"Authorization": f"Bearer {_probe_key}"} if _probe_key else {})
            async with websockets.connect(
                uri,
                compression=None,
                max_size=None,
                ping_interval=None,
                open_timeout=timeout_s,
                close_timeout=min(3.0, timeout_s),
                **({"additional_headers": _headers} if _headers else {}),
            ) as websocket:
                raw = await asyncio.wait_for(websocket.recv(), timeout=timeout_s)
                if isinstance(raw, str):
                    raw = raw.encode("utf-8")
                metadata = msgpack.unpackb(raw, raw=False)
                if not probe_inference:
                    return metadata, None
                if unavailable is not None or not observation:
                    return metadata, {
                        "ok": False, "skipped": True,
                        "note": unavailable or "未执行推理探针",
                    }
                # 第三层：推理探针。回包里的 numpy 数组依赖 msgpack_numpy 的
                # ext 注册才能解；这里没有它仅跳过本层，握手结论不受影响。
                try:
                    import msgpack_numpy  # type: ignore

                    msgpack_numpy.patch()
                except ImportError:
                    return metadata, {
                        "ok": False, "skipped": True,
                        "note": "本机缺少 msgpack_numpy，推理探针不可用",
                    }
                try:
                    payload = msgpack.packb(observation, use_bin_type=True)
                    request_at = time.perf_counter()
                    await websocket.send(payload)
                    raw_resp = await asyncio.wait_for(
                        websocket.recv(), timeout=infer_budget_s)
                    roundtrip_ms = (time.perf_counter() - request_at) * 1000.0
                    if isinstance(raw_resp, str):
                        return metadata, {
                            "ok": False,
                            "error": f"服务端返回文本错误：{raw_resp[:200]}",
                        }
                    response = msgpack.unpackb(raw_resp, raw=False)
                except BaseException as exc:  # 推理层失败 ≠ 连通失败
                    return metadata, {
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                # 服务端拒绝（缺键/字段不符）：harrix 的报错形态是
                # {"action": {}, "error": "'instruction'"}——必须原样带出，
                # 否则「测试连接」绿灯但配置根本跑不通（2026-09-18 修）。
                if isinstance(response, dict) and response.get("error"):
                    server_error = str(response["error"])
                    missing = _probe_missing_key(server_error)
                    error_text = f"服务端返回错误：{server_error}"
                    if missing:
                        error_text += (
                            f"（服务端要求键名「{missing}」——当前配置里对应"
                            "字段的键名与服务端期望不符，请核对高级字段名）"
                        )
                    return metadata, {
                        "ok": False,
                        "error": error_text,
                        **({"server_missing_key": missing} if missing else {}),
                    }
                outcome: dict = {
                    "ok": True,
                    "roundtrip_ms": round(roundtrip_ms, 1),
                    "payload_kb": round(len(payload) / 1024.0, 1),
                }
                timing = (
                    response.get("server_timing")
                    if isinstance(response, dict) else None
                )
                if isinstance(timing, dict):
                    outcome["server_timing"] = {
                        str(key): (
                            value
                            if isinstance(value, (str, int, float, bool))
                            or value is None
                            else repr(value)
                        )
                        for key, value in timing.items()
                    }
                infer = _finite_float((timing or {}).get("infer_ms")) \
                    if isinstance(timing, dict) else None
                queue = _finite_float((timing or {}).get("queue_ms")) \
                    if isinstance(timing, dict) else None
                if infer is not None:
                    queue = queue or 0.0
                    outcome["server_infer_ms"] = round(infer, 1)
                    outcome["queue_ms"] = round(queue, 2)
                    # 网络开销 = 客户端往返 − 服务端推理 − 服务端排队
                    # （上行观测 + 下行动作 chunk + 框架/调度）。
                    outcome["network_ms"] = round(
                        max(0.0, roundtrip_ms - infer - queue), 1)
                else:
                    outcome["server_infer_ms"] = None
                    outcome["network_ms"] = None
                    outcome["note"] = (
                        "服务端未上报 server_timing.infer_ms，无法拆分推理/网络"
                    )
                # 回包按生产解析器 + 当前 profile 校验：动作容器/键名/维度/左右
                # 长度任何一处对不上都会在这里报错——这正是「当前配置是否符合
                # 服务端模型」的可执行答案。解析器不可用时退回旧的手工清点
                # （只看 follow1_pos 行数，不报错）。
                action_count = None
                try:
                    from cerebellum_robot.vla import parse_response  # type: ignore

                    actions = parse_response(
                        profile, response,
                        skip_first_step=skip_first_step,
                    )
                    action_count = len(actions)
                except ImportError:
                    try:
                        # 动作 chunk 容器：pred（缺省退回顶层，与生产 profile 解析同款）。
                        container = (
                            response.get("pred")
                            if isinstance(response, dict) else None
                        )
                        if not isinstance(container, dict):
                            container = response if isinstance(response, dict) else {}
                        rows = container.get("follow1_pos")
                        if rows is not None:
                            # 首帧是当前姿态回显（生产按 skip_first_step 丢弃）。
                            action_count = max(0, len(rows) - 1)
                    except Exception:
                        pass
                except Exception as exc:
                    # 生产解析器拒绝 = 配置与服务端不符，连通再好也不该绿灯。
                    return metadata, {
                        "ok": False,
                        "error": (
                            "回包与当前配置不符（服务端已返回动作，但按本配置"
                            f"解析失败）：{exc}"
                        ),
                    }
                outcome["action_count"] = action_count
                return metadata, outcome

        metadata, infer_outcome = asyncio.run(_probe())
        handshake["ok"] = True
        handshake["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        if isinstance(metadata, dict):
            handshake["metadata"] = {
                str(key): (value if isinstance(value, (str, int, float, bool)) or value is None else repr(value))
                for key, value in metadata.items()
            }
        if infer_outcome is not None:
            result["inference"] = infer_outcome
    except BaseException as exc:  # noqa: BLE001 — surfaces as probe failure, not a 500
        handshake["error"] = f"{type(exc).__name__}: {exc}"
    result["handshake"] = handshake
    if handshake.get("ok"):
        result["ok"] = True
        server_meta = handshake.get("metadata") or {}
        if server_meta:
            result["model"] = server_meta.get("model")
            result["action_horizon"] = server_meta.get("action_horizon")
            result["action_dim"] = server_meta.get("action_dim")
        raw_transport = (
            metadata.get("image_transport")
            if isinstance(metadata, dict) else None
        )
        if isinstance(raw_transport, dict):
            supported = raw_transport.get("supported_view_encodings") or []
            preferred = raw_transport.get("default_view_encoding")
            aliases = {
                "base64": "base64_jpeg", "jpeg": "base64_jpeg",
                "base64_jpeg": "base64_jpeg", "jpeg_bytes": "jpeg_bytes",
                "base64_png": "base64_png", "png": "base64_png",
                "png_bytes": "png_bytes",
            }
            candidates = [preferred, *supported]
            for item in candidates:
                encoding = aliases.get(str(item or "").strip().lower())
                if encoding:
                    result["view_encoding"] = encoding
                    break
        # 用原始握手字典，不用下面为展示而 repr 过的 metadata：rtc 对象
        # 一旦变成字符串，`is True` 就永远是假。
        result["rtc_supported"] = _rtc_declared(metadata if isinstance(metadata, dict) else {})
        # 元数据没报 action_horizon 时用推理探针的实测步数兜底（真发一拍
        # 才知道的数，比元数据缺失就空着诚实）。
        if result.get("action_horizon") is None:
            inferred_horizon = (result.get("inference") or {}).get("action_count")
            if isinstance(inferred_horizon, int) and inferred_horizon > 0:
                result["action_horizon"] = inferred_horizon
    else:
        result["error"] = f"握手失败：{handshake.get('error')}"
    return result


def endpoint_api_key(uri, transport="auto", model_family="", *, options=None):
    """Reuse authentication only for the exact registered endpoint and model source."""
    from cerebellum_robot.action_catalog import source_id
    from data_sources.vla_secrets import api_key_for
    if not str(uri or "").strip():return ""
    hint={"id":"probe","transport":transport}
    if model_family:hint["model_family"]=model_family
    elif transport=="auto":hint["model_family"]="WALL"
    source=source_id(hint)
    registry=vla_backends() if options is None else {}
    choices=options if options is not None else registry.get("options") or list((registry.get("by_id") or {}).values())
    keys=set()
    for option in choices:
        if str(option.get("uri") or "").strip()!=str(uri or "").strip() or source_id(option)!=source:continue
        if transport not in {"auto",option.get("transport","harrix-msgpack")}:continue
        key=api_key_for(option["id"],uri=str(option["uri"]).strip())
        if key:keys.add(key)
    if len(keys)>1:raise ValueError("此服务地址保存了多份不同认证，请选择已有连接或填写本次 API key")
    return next(iter(keys),"")


def authentication_error(exc):
    """Authentication failures are independent of the model wire codec."""
    current=exc;seen=set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        status=getattr(getattr(current,"response",None),"status_code",None) or getattr(current,"status_code",None)
        if status in (401,403):return {"ok":False,"error_code":"authentication_failed","http_status":status,
            "error":f"服务鉴权失败（HTTP {status}），与传输协议无关。请填写有效 API key；同一服务地址已保存的认证会自动复用。"}
        current=current.__cause__ or current.__context__
    # Driver wrappers can retain the upstream HTTP status as a message only.
    if "HTTP 401" in str(exc) or "HTTP 403" in str(exc):
        status=401 if "HTTP 401" in str(exc) else 403
        return {"ok":False,"error_code":"authentication_failed","http_status":status,
            "error":f"服务鉴权失败（HTTP {status}），请填写有效 API key；不需要手动选择传输协议。"}
    return None


def probe_api_key(req):
    """A saved credential is bound to its registered destination and adapter."""
    inline = str(req.get("api_key") or "").strip()
    if inline:
        return inline
    backend_id = str(req.get("backend_id") or "").strip()
    if not backend_id:
        return endpoint_api_key(req.get("uri"),str(req.get("transport") or "auto"),str(req.get("model_family") or ""))
    entry = (vla_backends().get("by_id") or {}).get(backend_id)
    if not entry or (str(req.get("uri") or "").strip() != entry.get("uri")
                     or str(req.get("transport") or "harrix-msgpack") not in {"auto",entry.get("transport", "harrix-msgpack")}):
        raise ValueError("保存的密钥仅可用于原模型端点；修改地址或协议后请重新输入密钥")
    from data_sources.vla_secrets import api_key_for
    return api_key_for(backend_id,uri=str(entry["uri"]).strip())


def _probe_public_action(result, uri, timeout_s, probe_inference, api_key, embodiment):
    """Production public_v2 encoder/decoder; synthetic inputs, no device writes."""
    _vla_profile_validator()
    try:
        from cerebellum_robot.vla import infer_action_chunk
        from cerebellum_robot.action_public import ROBODOJO_ARX5, embodiment_name, validate_metadata
        embodiment='quanta_x1_pro/gripper-g' if embodiment=='auto' else embodiment_name(embodiment)
        observation, unavailable = _probe_observation()
        if unavailable and probe_inference:
            raise ValueError(unavailable)
        if not probe_inference:
            import msgpack
            from websockets.sync.client import connect
            with connect(uri, additional_headers={"Authorization": "Bearer " + api_key} if api_key else {},
                         proxy=None, open_timeout=timeout_s, close_timeout=2,
                         max_size=64*1024*1024, compression=None) as ws:
                metadata = msgpack.unpackb(ws.recv(timeout=timeout_s), raw=False)
            inference = None
        else:
            reply = infer_action_chunk(instruction="Hold the current pose.",
                state=observation["state"], views=observation["views"], uri=uri,
                transport_name="wallx-public-v2", api_key=api_key,
                unified_options={"embodiment": embodiment}, skip_first_step=False,
                timeout_s=60,isolated_connection=True)
            metadata = reply["metadata"]
            inference = dict(ok=True, action_count=reply["action_count"],
                             roundtrip_ms=round(reply["roundtrip_ms"], 1),
                             note="Synthetic observations; prediction only, no robot execution")
        validate_metadata(metadata)
        result.update(ok=True, model=metadata.get("model"), action_horizon=32,
                      rtc_supported=embodiment != ROBODOJO_ARX5 and metadata.get("rtc") is not False, rtc_source="WALL X public v2 documented contract", view_encoding="jpeg_bytes",
                      handshake=dict(ok=True, metadata={k: metadata.get(k) for k in
                          ("model", "model_version", "action_horizon", "row_dt_s")}),
                      inference=inference)
    except Exception as exc:
        result.update(authentication_error(exc) or dict(ok=False,error=f"{type(exc).__name__}: {exc}"))
    return result


def _probe_auto_action(result, uri, api_key, embodiment, *, timeout_s=15.0):
    """Identify the model wire with read-only inference; System0 is separate."""
    _vla_profile_validator()
    from cerebellum_robot.vla import infer_action_chunk
    if embodiment=='auto':embodiment='quanta_x1_pro/gripper-g'
    observation,unavailable=_probe_observation()
    if unavailable:return {**result,"ok":False,"error":unavailable}
    known=next((entry.get("transport") for entry in vla_backends().get("options",[]) if entry.get("uri")==uri),None)
    candidates=["wallx-public-v2","harrix-msgpack"]
    if known in candidates:candidates=[known]+[value for value in candidates if value!=known]
    errors=[]
    deadline = time.monotonic() + timeout_s
    for index, transport in enumerate(candidates):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            errors.append("探测超时")
            break
        attempt_timeout = remaining / (len(candidates) - index)
        try:
            reply=infer_action_chunk(instruction="Hold the current pose.",state=observation["state"],views=observation["views"],
                uri=uri,transport_name=transport,api_key=api_key,unified_options={"embodiment":embodiment},
                skip_first_step=transport!="wallx-public-v2",timeout_s=attempt_timeout,isolated_connection=True)
            metadata=reply["metadata"]
            return {**result,"ok":True,"transport":transport,"model":metadata.get("model"),
                "action_horizon":reply["action_count"],"rtc_supported":_rtc_declared(metadata),
                "view_encoding":"jpeg_bytes" if transport == "wallx-public-v2" else "base64_jpeg", "handshake":{"ok":True,"metadata":{key:metadata.get(key) for key in
                    ("model","model_version","action_horizon","row_dt_s")}},
                "inference":{"ok":True,"action_count":reply["action_count"],"roundtrip_ms":reply["roundtrip_ms"],
                    "note":"Protocol automatically verified; synthetic observation, no robot action"}}
        except Exception as exc:
            auth=authentication_error(exc)
            if auth:return {**result,**auth}
            from cerebellum_robot.vla import VLAServiceError
            if isinstance(exc,VLAServiceError) and exc.service_status!='invalid_request':
                return {**result,"ok":False,"transport":transport,"error":str(exc)}
            message=str(exc).replace(api_key,"[redacted]") if api_key else str(exc)
            errors.append(transport+": "+message[:250])
    return {**result,"ok":False,"error":"自动握手未识别可用协议："+"；".join(errors)}
