"""VLA 后端鉴权密钥的机密侧存储（独立于注册表）。

为什么单独一个文件
------------------
`vla_backends.json` 会被 /config 整份回显、随任务卡导出、进部署报告 ——
把 `sk-...` 写进去等于公开。所以密钥走这里：

  * 落在数据卷的 `vla_secrets.json`，权限 0600（与 settings 机密侧同款）；
  * 对外读面**只回** ``{set: true, tail: "***abcd"}``，永不回明文、永不导出；
  * 注册表条目里只记 ``api_key_set: true`` / ``api_key_tail``，不含密钥本体；
  * 执行侧（action_ops）按 backend id 取明文，优先级：
        条目内联 api_key（兼容旧包，不落盘） > 本机密文件 > 环境变量 VLA_API_KEY。

环境变量 VLA_API_KEY 仍是最省事的运维路径（容器级、不进任何文件），
本文件是给「WebUI 里直接填、重启后还在」准备的。
"""
from __future__ import annotations

import json
import os
import threading

from data_sources.data_root import data_path
import data_sources.json_store as json_store

#: 机密侧文件（数据卷内，与 vla_backends.json 同目录）。
VLA_SECRETS_PATH = os.environ.get(
    "CEREBELLUM_VLA_SECRETS_PATH", data_path("vla_secrets.json")
)
_LOCK = threading.RLock()


def _load() -> dict[str, str]:
    value = json_store.read_dict(VLA_SECRETS_PATH)
    if not isinstance(value, dict):
        return {}
    keys = value.get("api_keys")
    if not isinstance(keys, dict):
        return {}
    return {str(k): str(v) for k, v in keys.items()
            if isinstance(v, str) and v.strip()}


def _write(keys: dict[str, str], bindings: dict[str, str]) -> None:
    os.makedirs(os.path.dirname(VLA_SECRETS_PATH) or ".", exist_ok=True)
    json_store.write_json(VLA_SECRETS_PATH, {"schema_version": 2, "api_keys": keys, "endpoint_bindings": bindings},
                          fsync=True)
    try:
        os.chmod(VLA_SECRETS_PATH, 0o600)
    except OSError:  # noqa: BLE001 - 非 POSIX/权限受限时尽力而为
        pass


def api_key_for(backend_id: str, *, uri: str | None = None) -> str:
    """该后端的明文密钥（没有就空串）。**只在执行/探测路径调用**。"""
    rid = str(backend_id or "").strip()
    if not rid:
        return ""
    with _LOCK:
        value=json_store.read_dict(VLA_SECRETS_PATH) or {}
        bound=(value.get("endpoint_bindings") or {}).get(rid)
        if uri is not None and bound and bound != str(uri).strip():return ""
        key=(value.get("api_keys") or {}).get(rid, "")
        return key if isinstance(key,str) else ""


def set_api_key(backend_id: str, value: str, *, uri: str | None = None) -> None:
    """写入/覆盖（空串 = 删除）。"""
    rid = str(backend_id or "").strip()
    if not rid:
        raise ValueError("backend id 不能为空")
    key = str(value or "").strip()
    with _LOCK:
        keys = _load()
        bindings=dict((json_store.read_dict(VLA_SECRETS_PATH) or {}).get("endpoint_bindings") or {})
        if key:
            keys[rid] = key
            if uri is not None:bindings[rid]=str(uri).strip()
        else:
            keys.pop(rid, None)
            bindings.pop(rid, None)
        _write(keys,bindings)


def delete_api_key(backend_id: str) -> None:
    set_api_key(backend_id, "")


def public_view(backend_id: str) -> dict:
    """对外读面：只回「是否设置 + 尾号」，永不回明文。"""
    key = api_key_for(backend_id)
    return {"api_key_set": bool(key),
            "api_key_tail": (f"***{key[-4:]}" if len(key) >= 8 else None)}