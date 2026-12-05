#!/usr/bin/env python3
"""XR-Harness 拉起器域（2026-09 从 server.py 平移）：

* 配置/环境文件：XRH_CONFIG_PATH 与 XRH_ENV_PATH 的读、校验、落盘与归属修复
* 线上协议适配：模型名/列表地址的线上形态、设置命名空间合并、最小可用模型回填
* 对 harness 的 RPC：_xrh_rpc（JSON over HTTP，带超时与 Cookie）
* 三个入口：_post_xr_harness（POST /xr-harness）、_xr_harness_reload_launcher（重启拉起器）、
  _xr_harness_probe（GET /api/v1/xr-harness/probe 探针）

函数体逐行未改；凡是要读 server 的模块级状态/工具/常量（XRH_CONFIG_PATH / XRH_ENV_PATH /
_settings_snapshot / _brain_ctl_url / _xrh_bridge_url …）一律经 _srv() 延迟取——server 会
import 本模块，模块级反向依赖会成环；延迟取同时保住补丁语义（测试 patch
server.XRH_CONFIG_PATH / _xr_harness_load / _xr_harness_apply_runtime / _xrh_rpc 继续生效）。"""

import copy
import http.cookiejar
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from urllib.parse import urlsplit

import data_sources.json_store as json_store

__all__ = [
    'XRH_LOCK',
    '_xr_harness_fix_ownership',
    'XRH_ENV_KEYS',
    '_xr_harness_seed_from_env',
    '_xr_harness_load',
    '_xr_harness_public',
    '_xr_harness_validate',
    '_xr_harness_sync_env',
    '_model_base_for_wire',
    '_model_listing_url',
    'XRH_RUNTIME_TIMEOUT_S',
    'XRH_PROVIDER_ID',
    '_xrh_origin',
    '_xrh_rpc',
    '_xrh_settings_namespace',
    '_xrh_minimal_model',
    '_xrh_apply_settings_once',
    '_xr_harness_apply_runtime',
    '_post_xr_harness',
    '_xr_harness_reload_launcher',
    '_xr_harness_probe',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


XRH_LOCK = threading.RLock()


def _xr_harness_fix_ownership(path):
    """容器内平台跑 root,直接写出的账本/env 会是 root 属主——拉起器是宿主
    机 xr 用户,0600 + root 等于把它启动环境锁死。写完一律 chown 回数据卷
    属主;非 root/无权限时静默放过(开发档裸跑本就是同用户)。"""
    try:
        st = os.stat(os.path.dirname(path) or ".")
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass


XRH_ENV_KEYS = (
    ("XR_MODEL_BASE_URL", "model_base_url"),
    ("XR_MODEL_NAME", "model_name"),
    ("XR_MODEL_API_KEY", "model_api_key"),
)


def _xr_harness_seed_from_env():
    """首次启动(账本 JSON 尚不存在)时从拉起器 env 播种:env 是既成事实
    (手动布置的 URL/Key 不能因平台第一次保存就被静默抹掉);账本一旦建立,
    即转为账本权威——显式清空 Key 不会被 env 残留复活。"""
    try:
        with open(_srv().XRH_ENV_PATH, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return {}
    out = {}
    for env_key, cfg_key in XRH_ENV_KEYS:
        for line in lines:
            m = re.match(rf"^\s*(?:export\s+)?{env_key}=(.*)$", line)
            if m:
                out[cfg_key] = m.group(1).strip()
    return out


def _xr_harness_load():
    raw = json_store.read_dict(_srv().XRH_CONFIG_PATH)
    if raw is None:
        raw = _xr_harness_seed_from_env()
    if not raw:
        raw = {}
    return {
        "auto_launch": bool(raw.get("auto_launch", False)),
        "model_base_url": str(raw.get("model_base_url") or "").strip(),
        "model_name": str(raw.get("model_name") or "").strip(),
        "model_api_key": str(raw.get("model_api_key") or ""),
    }


def _xr_harness_public(cfg):
    key = cfg["model_api_key"]
    return {
        "auto_launch": cfg["auto_launch"],
        "model_base_url": cfg["model_base_url"],
        "model_name": cfg["model_name"],
        # API Key 不出账:只回报存在位与尾号,页面据此提示「已保存」。
        "api_key_set": bool(key),
        "api_key_tail": key[-4:] if len(key) >= 4 else "",
        "env_path": _srv().XRH_ENV_PATH,
    }


def _xr_harness_validate(cfg):
    base = cfg["model_base_url"]
    if base:
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return "基座模型 URL 必须是 http(s)://host 形"
    if cfg["auto_launch"] and not base:
        return "启用大脑需要先填基座模型 URL"
    if cfg["auto_launch"] and not cfg["model_name"]:
        return "启用大脑需要先填模型名"
    return None


def _xr_harness_sync_env(cfg):
    """把三个 XR_MODEL_* 键同步进拉起器 env 文件:其余行原样保留,空值=删行;
    tmp + replace 原子写,0600(含密钥)。整个读-改-写持锁,防并发交错。"""
    with XRH_LOCK:
        try:
            with open(_srv().XRH_ENV_PATH, "r", encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except FileNotFoundError:
            lines = []
        values = {env_k: cfg[cfg_k] for env_k, cfg_k in XRH_ENV_KEYS}
        seen = set()
        out = []
        for line in lines:
            m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=", line)
            if m and m.group(1) in values:
                seen.add(m.group(1))
                if values[m.group(1)]:
                    out.append(f"{m.group(1)}={values[m.group(1)]}")
                continue
            out.append(line)
        for env_key, _cfg_key in XRH_ENV_KEYS:
            if env_key not in seen and values[env_key]:
                out.append(f"{env_key}={values[env_key]}")
        os.makedirs(os.path.dirname(_srv().XRH_ENV_PATH) or ".", exist_ok=True)
        tmp = _srv().XRH_ENV_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, _srv().XRH_ENV_PATH)
    _xr_harness_fix_ownership(_srv().XRH_ENV_PATH)


def _model_base_for_wire(raw):
    """Normalize a user-entered OpenAI URL only at an outbound boundary.

    The WebUI deliberately keeps the exact value the operator pasted, so a
    complete ``.../chat/completions`` URL remains visible and editable.  The
    platform's model callers and the v2 adapter both need the API base instead;
    stripping the terminal route here prevents a second route from being
    appended while preserving every deployment-specific path before it.
    """
    value = str(raw or "").strip().rstrip("/")
    suffix = "/chat/completions"
    if value.lower().endswith(suffix):
        return value[:-len(suffix)].rstrip("/")
    return value


def _model_listing_url(raw):
    return _model_base_for_wire(raw) + "/models"


def _model_chat_url(raw):
    return _model_base_for_wire(raw) + "/chat/completions"


# ── XR-Harness v2 live settings bridge ─────────────────────────────────────
# The v2 public launcher owns browser authentication and exposes the ordinary
# DSH RPC carrier.  The platform is a same-host service, so it can use the same
# carrier with a short-lived CookieJar: GET / performs the launch-token
# exchange in xr-web, then settings/describe + settings/mutate apply the
# operator's platform panel to the already-running v2 process.  This keeps the
# platform decoupled from the removed legacy 5059 launcher.
XRH_RUNTIME_TIMEOUT_S = 8
XRH_PROVIDER_ID = "xr"


def _xrh_origin(root):
    parsed = urlsplit(root)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def _xrh_rpc(method, args, timeout_s=XRH_RUNTIME_TIMEOUT_S):
    """Call one authenticated XR-Harness v2 RPC and return ``result.value``.

    A fresh cookie jar per call is intentional: the public launcher's cookie is
    scoped to its current authority/process, and bootstrapping each short
    settings operation avoids a stale-cookie cache after a supervised restart.
    ``RuntimeError`` messages are safe for the WebUI (they contain no cookie or
    API key).
    """
    root = _srv()._xrh_bridge_url().rstrip("/")
    if not root:
        raise RuntimeError("XR-Harness v2 地址为空")
    origin = _xrh_origin(root)
    root_url = root + "/"
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def headers(accept):
        out = {"Accept": accept}
        if origin:
            out["Origin"] = origin
            out["Referer"] = root_url
        return out

    def bootstrap():
        request = urllib.request.Request(root_url, headers=headers("text/html"))
        with opener.open(request, timeout=timeout_s) as response:
            response.read(1_000_000)

    def invoke():
        request_id = f"platform-{uuid.uuid4().hex}"
        body = json.dumps({
            "type": "client-request",
            "rpcId": request_id,
            "method": method,
            "payload": {"args": args},
        }, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{root}/api/{method}", data=body, method="POST",
            headers={**headers("application/json"), "Content-Type": "application/json"},
        )
        with opener.open(request, timeout=timeout_s) as response:
            return json.loads(response.read(4_000_000).decode("utf-8", "replace"))

    try:
        bootstrap()
    except urllib.error.HTTPError as exc:
        # A direct upstream URL (rather than xr-web) may not expose the token
        # exchange.  Still try the RPC once; an intentionally open deployment
        # can accept it without a browser cookie.
        if exc.code != 401:
            raise RuntimeError(f"XR-Harness v2 引导失败: HTTP {exc.code}") from exc
    except Exception as exc:
        raise RuntimeError(f"XR-Harness v2 不可达: {exc}") from exc

    try:
        envelope = invoke()
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            raise RuntimeError(f"XR-Harness v2 RPC HTTP {exc.code}") from exc
        try:
            bootstrap()
            envelope = invoke()
        except Exception as retry_exc:
            if isinstance(retry_exc, urllib.error.HTTPError):
                raise RuntimeError(f"XR-Harness v2 RPC HTTP {retry_exc.code}") from retry_exc
            raise RuntimeError(f"XR-Harness v2 RPC 重试失败: {retry_exc}") from retry_exc
    except Exception as exc:
        raise RuntimeError(f"XR-Harness v2 RPC 失败: {exc}") from exc

    if not isinstance(envelope, dict):
        raise RuntimeError(f"XR-Harness v2 RPC {method} 回包不是对象")
    result = envelope.get("result")
    if not isinstance(result, dict) or result.get("ok") is not True:
        detail = result.get("error") if isinstance(result, dict) else None
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("code")
        raise RuntimeError(f"XR-Harness v2 RPC {method} 被拒绝: {detail or '未知原因'}")
    if "value" not in result:
        raise RuntimeError(f"XR-Harness v2 RPC {method} 缺少 value")
    return result["value"]


def _xrh_settings_namespace(described, namespace):
    if not isinstance(described, dict):
        return None
    namespaces = described.get("namespaces")
    if not isinstance(namespaces, list):
        return None
    return next((item for item in namespaces
                 if isinstance(item, dict) and item.get("ns") == namespace), None)


def _xrh_minimal_model(model_id):
    return {
        "id": model_id,
        "name": model_id,
        "contextWindow": 262144,
        "maxTokens": 32768,
    }


def _xrh_apply_settings_once(cfg, timeout_s):
    described = _srv()._xrh_rpc("settings/describe", {}, timeout_s=timeout_s)
    llm_ns = _xrh_settings_namespace(described, "llm-pi-ai")
    default_ns = _xrh_settings_namespace(described, "agent-default-model")
    if llm_ns is None or default_ns is None:
        missing = "、".join(ns for ns, value in (
            ("llm-pi-ai", llm_ns), ("agent-default-model", default_ns),
        ) if value is None)
        raise RuntimeError(f"XR-Harness v2 缺少配置命名空间: {missing}")

    desired_url = str(cfg.get("model_base_url") or "").strip()
    desired_model = str(cfg.get("model_name") or "").strip()
    llm_value = llm_ns.get("value") if isinstance(llm_ns.get("value"), dict) else {}
    providers = llm_value.get("providers")
    route = providers.get(XRH_PROVIDER_ID) if isinstance(providers, dict) else None
    llm_ops = []
    if isinstance(route, dict):
        if route.get("baseURL") != desired_url:
            llm_ops.append({
                "op": "set", "path": ["providers", XRH_PROVIDER_ID, "baseURL"],
                "value": desired_url,
            })
        models = route.get("models")
        if desired_model and isinstance(models, list):
            model_ids = {
                item.get("id") for item in models
                if isinstance(item, dict) and isinstance(item.get("id"), str)
            }
            if desired_model not in model_ids:
                next_models = copy.deepcopy(models)
                next_models.append(_xrh_minimal_model(desired_model))
                llm_ops.append({
                    "op": "set", "path": ["providers", XRH_PROVIDER_ID, "models"],
                    "value": next_models,
                })
    else:
        # The XR profile normally seeds this route.  Keeping a complete
        # fallback makes a fresh settings file self-healing without asking an
        # operator to open DSH's advanced settings page first.
        llm_ops.append({
            "op": "set", "path": ["providers", XRH_PROVIDER_ID],
            "value": {
                "displayName": "XR Base Model",
                "apiKeyEnv": "XR_MODEL_API_KEY",
                "api": "openai-completions",
                "baseURL": desired_url,
                "compat": {"thinkingFormat": "deepseek"},
                "models": [_xrh_minimal_model(desired_model)],
            },
        })
    if llm_ops:
        _srv()._xrh_rpc("settings/mutate", {
            "ns": "llm-pi-ai",
            "ops": llm_ops,
            "expectedRevision": llm_ns.get("revision"),
        }, timeout_s=timeout_s)

    default_value = default_ns.get("value") if isinstance(default_ns.get("value"), dict) else {}
    default_ops = []
    if default_value.get("provider") != XRH_PROVIDER_ID:
        default_ops.append({"op": "set", "path": ["provider"], "value": XRH_PROVIDER_ID})
    if desired_model and default_value.get("model") != desired_model:
        default_ops.append({"op": "set", "path": ["model"], "value": desired_model})
    if default_ops:
        _srv()._xrh_rpc("settings/mutate", {
            "ns": "agent-default-model",
            "ops": default_ops,
            "expectedRevision": default_ns.get("revision"),
        }, timeout_s=timeout_s)
    return {
        "ok": True,
        "mode": "v2-settings",
        "brain_running": True,
        "bridge_running": True,
        "provider": XRH_PROVIDER_ID,
        "model": desired_model,
    }


def _xr_harness_apply_runtime(cfg, timeout_s=XRH_RUNTIME_TIMEOUT_S):
    """Apply platform XR settings to the live v2 host, best effort.

    Settings writes are retried once after a concurrent-revision failure.  A
    supervised v2 process may be between restarts; in that case the platform
    JSON/env ledger still succeeds and the returned failure tells the UI to
    retry, without touching the robot or blocking the settings save.
    """
    if not cfg.get("model_base_url") or not cfg.get("model_name"):
        return {"ok": False, "error": "模型 URL/模型名未完整配置"}
    last_error = None
    for _attempt in range(2):
        try:
            return _xrh_apply_settings_once(cfg, timeout_s)
        except Exception as exc:
            last_error = exc
            if "changed since it was read" not in str(exc):
                break
    return {"ok": False, "error": f"XR-Harness v2 参数暂未同步: {last_error}"}


def _post_xr_harness(req):
    if not isinstance(req, dict):
        return {"ok": False, "error": "invalid json"}, 400
    cfg = _srv()._xr_harness_load()
    # 缺省=保持;model_api_key 显式空串=清除(GET 永不回明文,靠这个改/清)。
    if "auto_launch" in req:
        cfg["auto_launch"] = bool(req.get("auto_launch"))
    if "model_base_url" in req:
        cfg["model_base_url"] = str(req.get("model_base_url") or "").strip()
    if "model_name" in req:
        cfg["model_name"] = str(req.get("model_name") or "").strip()
    if "model_api_key" in req:
        cfg["model_api_key"] = str(req.get("model_api_key") or "").strip()
    err = _xr_harness_validate(cfg)
    if err:
        return {"ok": False, "error": err}, 400
    with XRH_LOCK:
        json_store.write_json(_srv().XRH_CONFIG_PATH, cfg)
        _xr_harness_fix_ownership(_srv().XRH_CONFIG_PATH)
    try:
        _xr_harness_sync_env(cfg)
    except OSError as exc:
        return {"ok": False, "error": f"env 同步失败(配置已保存,请重试): {exc}"}, 500
    # v2 已由 xr-web/宿主监督进程管理，不再依赖旧的 5059 /reload 控制面。
    # 保存后把同一份配置增量写入 v2 settings；写失败不阻断平台账本，页面
    # 按回执提示稍后重试。auto_launch=开时沿用 reload 字段名，兼容现有 UI。
    out = {"ok": True, "config": _xr_harness_public(cfg)}
    runtime = _srv()._xr_harness_apply_runtime(cfg)
    out["runtime"] = runtime
    if cfg["auto_launch"]:
        out["reload"] = runtime
    return out, 200


def _xr_harness_reload_launcher(timeout_s=20):
    """POST 拉起器 /reload:整套重启(停→覆盖式重读 env→起),让刚写进 env
    文件的 XR_MODEL_* 立即进大脑与桥(桥 settings base 层随重启重播种)。
    best-effort:探不到/超时/非 2xx 都不阻断保存,原因如实回(页面据此显示
    「已重启生效/下次启动生效」)。超时给 20s——拉起器自身等大脑健康的上限
    就是 10s,给短了会在重载进行中把 HTTP 读断,报错与事实不符(重载本身
    会照常完成)。鉴权:回环控制面默认免 token;启了 XR_BRAIN_LAUNCHER_TOKEN
    的部署用 env CEREBELLUM_BRAIN_CTL_TOKEN 显式给一份(拉起器永不回退大脑
    token,这里同样不借用)。"""
    url = _srv()._brain_ctl_url().rstrip("/") + "/reload"
    http_req = urllib.request.Request(
        url, data=b"{}", method="POST",
        headers={"Content-Type": "application/json"})
    ctl_token = os.environ.get("CEREBELLUM_BRAIN_CTL_TOKEN", "").strip()
    if ctl_token:
        http_req.add_header("Authorization", f"Bearer {ctl_token}")
    try:
        with urllib.request.urlopen(http_req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"拉起器 HTTP {exc.code}"}
    except Exception as exc:
        return {"ok": False, "error": f"拉起器不可达: {exc}"}
    if not isinstance(body, dict) or not body.get("ok"):
        reason = body.get("error") if isinstance(body, dict) else None
        return {"ok": False, "error": f"拉起器拒绝重载: {reason or '未知原因'}"}
    return {
        "ok": True,
        "brain_running": bool((body.get("brain") or {}).get("running")),
        "bridge_running": bool((body.get("bridge") or {}).get("running")),
    }


def _xr_harness_probe(timeout_s=8):
    """启用前置联通性自检。

    优先 GET ``{base}/models`` 并核对模型名。部分兼容网关只实现
    ``/chat/completions``，对 ``/models`` 返回 400/404/405/501；此时发送一个
    1-token 的无业务数据请求验证所选模型。探不通仍以 200(ok=False + 可读
    原因)返回，避免把探测动作伪装成资源错误。
    """
    cfg = _srv()._xr_harness_load()
    if not cfg["model_base_url"]:
        return {"ok": False, "error": "未配置基座模型 URL"}, 200
    url = _model_listing_url(cfg["model_base_url"])
    http_req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if cfg["model_api_key"]:
        http_req.add_header("Authorization", f"Bearer {cfg['model_api_key']}")
    try:
        with urllib.request.urlopen(http_req, timeout=timeout_s) as resp:
            data = json.loads(resp.read(200_000).decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read(300).decode("utf-8", "replace")
        if exc.code not in (400, 404, 405, 501):
            return {"ok": False, "error": f"HTTP {exc.code}: {detail[:200]}"}, 200
        # 模型列表是可选兼容面。用极小 chat 请求确认服务和具体模型，既不
        # 上传机器人观测，也不因网关缺少 /models 把 Agent 模式永久挡住。
        body = json.dumps({
            "model": cfg["model_name"],
            "messages": [{"role": "user", "content": "Reply OK."}],
            "max_tokens": 1,
            "stream": False,
        }).encode("utf-8")
        chat_req = urllib.request.Request(
            _model_chat_url(cfg["model_base_url"]), data=body, method="POST",
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )
        if cfg["model_api_key"]:
            chat_req.add_header("Authorization", f"Bearer {cfg['model_api_key']}")
        try:
            with urllib.request.urlopen(chat_req, timeout=timeout_s) as resp:
                chat = json.loads(resp.read(200_000).decode("utf-8", "replace"))
        except urllib.error.HTTPError as chat_exc:
            chat_detail = chat_exc.read(300).decode("utf-8", "replace")
            return {"ok": False,
                    "error": f"模型列表不可用，推理探测 HTTP {chat_exc.code}: "
                             f"{chat_detail[:160]}"}, 200
        except Exception as chat_exc:
            return {"ok": False,
                    "error": f"模型列表不可用，推理探测失败: {chat_exc}"}, 200
        if not isinstance(chat, dict) or not isinstance(chat.get("choices"), list):
            return {"ok": False, "error": "模型列表不可用，推理探测回包缺少 choices"}, 200
        return {"ok": True, "models": [], "model_listed": None,
                "probe": "chat_completion"}, 200
    except Exception as exc:
        return {"ok": False, "error": f"基座模型不可达: {exc}"}, 200
    models = []
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        models = [str(m["id"]) for m in data["data"] if isinstance(m, dict) and m.get("id")]
    listed = (cfg["model_name"] in models) if models else None
    return {"ok": True, "models": models[:30], "model_listed": listed}, 200
