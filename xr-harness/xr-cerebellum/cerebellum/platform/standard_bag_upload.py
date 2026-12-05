"""Upload locally exported standard bags using an operator-supplied configuration.

Set CEREBELLUM_STANDARD_BAG_UPLOAD_CONFIG to a private JSON file. See the
Cerebellum deployment guide for OSS, STS, and presigned PUT formats.
"""
import json
import os
import time
from urllib.parse import urlsplit

_CONFIG_ENV = "CEREBELLUM_STANDARD_BAG_UPLOAD_CONFIG"
_UPSTREAM_TIMEOUT_S = 300.0
_UPLOAD_AUDIT_NAME = "standard_bag_upload.jsonl"


def _config_path():
    return os.environ.get(_CONFIG_ENV, "").strip()


def _settings_prefix_override():
    """Return the optional bucket prefix set in platform settings."""
    try:
        import data_sources.settings_store as settings_store
        value = settings_store._settings_snapshot().get("upload_prefix")
    except Exception:  # noqa: BLE001 - 设置面故障静默回落文件配置
        return None
    text = str(value or "").strip().strip("/")
    return (text + "/") if text else None


def resolve_upload_config():
    """Read only the file explicitly configured for this deployment."""
    path = _config_path()
    if not path or not os.path.isfile(path):
        return None, path
    try:
        with open(path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, ValueError) as exc:
        return {"mode": "__invalid__", "detail": "%s: %s" % (
            type(exc).__name__, exc)}, path
    if not isinstance(config, dict):
        return {"mode": "__invalid__", "detail": "config root must be a JSON object"}, path
    if not str(config.get("mode") or "").strip():
        return None, path
    override = _settings_prefix_override()
    if override is not None:
        config["prefix"] = override
    return config, path


def _oss_key(config, remote_name):
    prefix = str(config.get("prefix") or "").strip().strip("/")
    return f"{prefix}/{remote_name}" if prefix else remote_name


def _oss_upload(tar_path, remote_name, config, timeout_s, progress_cb=None,
                auth=None, cancel_check=None, resume=None):
    """oss2 SDK 直传；返回 {"code": ...} 风格结果或抛异常给调用侧。

    auth 缺省用静态 AK/SK（oss2.Auth）；sts 模式传入 oss2.StsAuth。
    progress_cb(bytes_consumed, total_bytes) 直接接 oss2 的分片进度回调。
    cancel_check/resume 见 _oss_multipart_upload（断点续传 + 取消账本）。"""
    endpoint = str(config.get("endpoint") or "").strip()
    bucket_name = str(config.get("bucket") or "").strip()
    key = _oss_key(config, remote_name)
    # 字段校验先于 import oss2：没装 SDK 的开发机上配置错误要报「配置缺字段」
    # 而不是「oss2 未安装」（旧顺序的实测教训，test_oss_missing_fields 护航）。
    if auth is None:
        ak = str(config.get("access_key_id") or "").strip()
        sk = str(config.get("access_key_secret") or "").strip()
        if not (endpoint and bucket_name and ak and sk):
            return {"ok": False,
                    "error": ("oss config requires endpoint/bucket/"
                              "access_key_id/access_key_secret"),
                    "status": 0}
    elif not (endpoint and bucket_name):
        return {"ok": False,
                "error": "oss config requires endpoint/bucket",
                "status": 0}
    import oss2  # lazy: production pip 新增依赖，导入失败时清楚报错
    if auth is None:
        auth = oss2.Auth(ak, sk)
    bucket = oss2.Bucket(auth, endpoint, bucket_name,
                         connect_timeout=min(float(config.get(
                             "connect_timeout_s") or 30), float(timeout_s)))
    # 不用 oss2.resumable_upload：它对账断点要调 list_parts，而实测厂商 STS
    # 策略只授 PutObject/InitiateMultipartUpload/UploadPart/CompleteMultipart
    # （ListParts/Abort 均 403，2026-09-16 实机探针）——resumable 直接死于
    # 第一步。自写分片循环跳过对账：本地分片账本持久化在 upload_queue，
    # 下轮带 resume 只补缺片（每轮新 STS token 也能续）。
    state = _oss_multipart_upload(
        bucket, oss2, key, tar_path,
        part_size=int(config.get("part_size") or 0) or None,
        progress_cb=progress_cb, cancel_check=cancel_check, resume=resume)
    if not state.get("ok"):
        out = {"ok": False, "error": str(state.get("error") or "upload failed"),
               "status": 0, "oss_key": key,
               "cancelled": bool(state.get("cancelled"))}
        if state.get("upload_id"):
            out["resume_state"] = {"upload_id": state["upload_id"],
                                   "parts": state.get("parts") or [],
                                   "consumed_bytes": int(
                                       state.get("consumed_bytes") or 0)}
        return out
    # 可直接访问的对象 URL（虚拟主机式）：https://<bucket>.<endpoint-host>/<key>
    # ——前端「复制地址」用；bucket 私读时浏览器打开需凭证，但 OSS 控制台/
    # 工具里这段地址就是对象定位符。
    host = endpoint.split("//")[-1].strip("/")
    return {"ok": True, "error": "", "status": 200, "oss_key": key,
            "remote_url": f"https://{bucket_name}.{host}/{key}"}


def _oss_multipart_upload(bucket, oss2, key, tar_path, *, part_size=None,
                          progress_cb=None, cancel_check=None, resume=None):
    """分片直传（init → upload_part*→ complete）：不查 list_parts。

    小文件（≤ part_size）走单次 put_object（自带 progress_callback）；大文件
    逐片上传、每片完成回调累计字节。

    断点续传（2026-09-16）：resume={upload_id, parts:[[n,etag],…]} 传入上一
    轮的已完成分片账本——同号分片直接跳过只补缺片（STS 策略无 ListParts，
    服务端有什么以本地账本为准；upload_id 已被 OSS 回收时 NoSuchUpload/404
    → 整包重来一次）。任何一步失败不抛异常，返回状态字典：

      {"ok", "cancelled", "error", "upload_id", "parts"[[n,etag]…],
       "consumed_bytes"}
    ok=True 表示 complete 落成；cancelled/失败时 parts 账本随行，调用方
    （upload_queue）持久化后下轮续传。cancel_check 在分片边界轮询，置位即
    停（不 abort：upload_id + 已传分片就是续传资产，Abort 也被 STS 拒）。"""
    total = os.path.getsize(tar_path)
    default_part = 8 * 1024 * 1024
    chunk_size = max(100 * 1024, int(part_size or default_part))
    if total <= chunk_size:
        kwargs = {}
        if progress_cb is not None:
            kwargs["progress_callback"] = progress_cb
        try:
            with open(tar_path, "rb") as handle:
                bucket.put_object(key, handle, **kwargs)
            return {"ok": True, "cancelled": False, "error": "",
                    "upload_id": None, "parts": [], "consumed_bytes": total}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "cancelled": False,
                    "error": "%s: %s" % (type(exc).__name__, exc),
                    "upload_id": None, "parts": [], "consumed_bytes": 0}
    from oss2.models import PartInfo
    try:
        from oss2.exceptions import OssError
    except ImportError:  # 测试替身的 oss2 非包：任何异常走通用失败分支
        OssError = ()

    def _state(ok, cancelled, error, upload_id, done_map, consumed):
        return {"ok": ok, "cancelled": cancelled, "error": error,
                "upload_id": upload_id,
                "parts": [[n, e] for n, e in sorted(done_map.items())],
                "consumed_bytes": consumed}

    upload_id, done_map, reused = None, {}, False
    if resume and isinstance(resume, dict):
        rid = str(resume.get("upload_id") or "")
        try:
            ledger = {int(n): str(e) for n, e in (resume.get("parts") or [])}
        except (TypeError, ValueError):
            ledger = {}
        if rid and ledger:
            upload_id, done_map, reused = rid, ledger, True
    part_count = (total + chunk_size - 1) // chunk_size
    if not reused:
        try:
            upload_id = bucket.init_multipart_upload(key).upload_id
        except Exception as exc:  # noqa: BLE001
            return _state(False, False, "%s: %s" % (type(exc).__name__, exc),
                          None, {}, 0)
    consumed = min(len(done_map) * chunk_size, total)
    parts = [PartInfo(n, done_map[n]) for n in sorted(done_map)]
    try:
        with open(tar_path, "rb") as handle:
            for number in range(1, part_count + 1):
                if number in done_map:
                    continue
                if cancel_check is not None and cancel_check():
                    return _state(False, True, "已取消（保留分片账本，可续传）",
                                  upload_id, done_map, consumed)
                handle.seek((number - 1) * chunk_size)
                chunk = handle.read(chunk_size)
                result = bucket.upload_part(key, upload_id, number, chunk)
                done_map[number] = result.etag
                parts.append(PartInfo(number, result.etag))
                consumed = min(number * chunk_size, total)
                if progress_cb is not None:
                    try:
                        progress_cb(consumed, total)
                    except Exception:  # noqa: BLE001 - 进度回调绝不影响上传
                        pass
        bucket.complete_multipart_upload(key, upload_id, parts)
        return _state(True, False, "", upload_id, done_map, total)
    except OssError as exc:
        # 账本续传的 upload_id 被服务端回收：整包重来一次（只回落一层）。
        if reused and getattr(exc, "status", 0) == 404:
            outcome = _oss_multipart_upload(
                bucket, oss2, key, tar_path, part_size=part_size,
                progress_cb=progress_cb, cancel_check=cancel_check, resume=None)
            outcome["restarted"] = True
            return outcome
        return _state(False, False, "%s: %s" % (type(exc).__name__, exc),
                      upload_id, done_map, consumed)
    except Exception as exc:  # noqa: BLE001
        return _state(False, False, "%s: %s" % (type(exc).__name__, exc),
                      upload_id, done_map, consumed)

# STS 临时凭证（厂商同款语义：role key 换一次性 OSS 凭证，不落静态 AK/SK）。
# 进程内缓存到过期前 5 分钟；fetch 失败抛异常给上传分支统一记 error。
_STS_CACHE = {"sig": None, "auth": None, "refresh_after": 0.0}
_STS_REFRESH_MARGIN_S = 300.0


def _parse_sts_expiration(value):
    import datetime
    raw = str(value or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = datetime.datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.timestamp()
    return None


def _fetch_sts_auth(config):
    """POST role 凭证到 sts_service_url 换 oss2.StsAuth（带进程内缓存）。

    请求/响应契约对齐厂商 robot_log 的 sts_credentials_fetcher：body
    {access_key_id, access_key_secret}；响应多格式兼容
    {AccessKeyId|access_key_id|accessKey, AccessKeySecret|secretKey,
     SecurityToken|security_token|sessionToken, Expiration|expiration}，
    可包一层 {code, data}。"""
    import urllib.request
    endpoint = str(config.get("endpoint") or "").strip()
    bucket = str(config.get("bucket") or "").strip()
    url = str(config.get("sts_service_url") or "").strip()
    role_ak = str(config.get("role_access_key_id") or "").strip()
    role_sk = str(config.get("role_access_key_secret") or "").strip()
    if not (endpoint and bucket and url and role_ak and role_sk):
        raise ValueError("sts config requires endpoint/bucket/sts_service_url/"
                         "role_access_key_id/role_access_key_secret")
    sig = (url, role_ak)
    now = time.time()
    cached = _STS_CACHE
    if (cached["sig"] == sig and cached["auth"] is not None
            and now < cached["refresh_after"]):
        return cached["auth"]
    body = json.dumps({"access_key_id": role_ak,
                       "access_key_secret": role_sk}).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read())
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    ak = (data.get("AccessKeyId") or data.get("access_key_id")
          or data.get("accessKey") or "")
    sk = (data.get("AccessKeySecret") or data.get("access_key_secret")
          or data.get("secretKey") or "")
    token = (data.get("SecurityToken") or data.get("security_token")
             or data.get("sessionToken") or "")
    if not (ak and sk and token):
        raise ValueError("STS response missing credentials "
                         "(keys: %s)" % ",".join(sorted(data.keys())))
    import oss2
    auth = oss2.StsAuth(ak.strip(), sk.strip(), token.strip())
    expires_at = _parse_sts_expiration(
        data.get("Expiration") or data.get("expiration"))
    cached["sig"] = sig
    cached["auth"] = auth
    cached["refresh_after"] = ((expires_at - _STS_REFRESH_MARGIN_S)
                               if expires_at else now + 600.0)
    return auth


def _presigned_upload(tar_path, remote_name, config, timeout_s, progress_cb=None):
    """预签名 URL 流式 PUT（零依赖兜底）。"""
    import urllib.request
    import urllib.error

    template = str(config.get("url_template") or "").strip()
    if not template:
        return {"ok": False, "error": "presigned_url_template config "
                "requires url_template", "status": 0}
    bag_name = remote_name[:-4] if remote_name.endswith(".tar") else remote_name
    url = template.replace("{bag_name}", bag_name)
    try:
        parts = urlsplit(url)
    except ValueError:
        return {"ok": False, "error": "invalid presigned PUT URL", "status": 0}
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return {"ok": False, "error": "invalid presigned PUT URL", "status": 0}
    # The path and query can both contain credentials. Record the destination origin only.
    remote = f"{parts.scheme}://{parts.netloc}"
    size = os.path.getsize(tar_path)
    try:
        handle = open(tar_path, "rb")
    except OSError as exc:
        return {"ok": False,
                "error": "open tar failed: %s: %s" % (type(exc).__name__, exc),
                "status": 0}
    # http.client 在显式 Content-Length 下按块流式读 file-like body，
    # 不落内存整读（GB 级 tar 也能稳定上传）。progress 模式换成计数包装：
    # 读多少字节回调多少，与 oss2 的 (consumed, total) 语义一致。
    body_src = handle
    if progress_cb is not None:
        class _CountingReader:
            def __init__(self, fh, total):
                self._fh = fh
                self._total = total
                self._consumed = 0

            def read(self, block_size=-1):
                chunk = self._fh.read(block_size)
                if chunk:
                    self._consumed += len(chunk)
                    try:
                        progress_cb(self._consumed, self._total)
                    except Exception:  # noqa: BLE001 - 进度回调绝不影响上传
                        pass
                return chunk

        body_src = _CountingReader(handle, size)
    try:
        request = urllib.request.Request(url, data=body_src, method="PUT")
        request.add_header("Content-Length", str(size))
        request.add_header("Content-Type", "application/x-tar")
        with urllib.request.urlopen(request, timeout=float(timeout_s)) as resp:
            status = int(resp.status)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        exc.close()
    except Exception as exc:  # noqa: BLE001 - transport errors may include the signed URL
        return {"ok": False, "error": f"presigned PUT failed ({type(exc).__name__})",
                "status": 0, "remote": remote}
    finally:
        handle.close()
    ok = status in (200, 201, 204)
    return {"ok": ok, "error": "" if ok else f"http {status}", "status": status, "remote": remote}


def _audit_record(package_dir, record):
    """每次上传尝试落一条 JSONL 审计到包内（归档失败不影响主流程）。"""
    try:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with open(os.path.join(package_dir, _UPLOAD_AUDIT_NAME), "a",
                  encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def upload_standard_bag(package_dir, bag_name, config=None, timeout_s=None,
                        progress_cb=None, cancel_check=None, resume=None):
    """Upload <package_dir>/<bag_name>.tar to the cloud destination.

    返回值 {"ok": bool, "bag_name", "file", "size_bytes", "transport",
           "remote", "error", "status"}；任何失败都返回 dict（含 error），
    不向调用侧抛：收割/上传任何一侧的故障都不应击穿 HTTP 路由层。
    progress_cb(bytes_consumed, total_bytes) 由支持的通道尽力回调（oss
    分片 / presigned 读块），不支持时静默无回调。
    cancel_check()→True 在分片边界取消（返回 cancelled=True + resume_state
    分片账本）；resume={upload_id, parts} 续传上一轮账本（仅 oss/sts 通道，
    presigned 单次 PUT 无分片可续）。"""
    timeout_s = float(timeout_s if timeout_s is not None else _UPSTREAM_TIMEOUT_S)
    tar_path = os.path.join(package_dir, bag_name + ".tar")
    base = {
        "ok": False,
        "bag_name": bag_name,
        "file": os.path.basename(tar_path),
        "size_bytes": 0,
        "transport": "",
        "remote": "",
        "error": "",
        "status": 0,
        "timestamp_unix_ms": int(time.time() * 1000),
    }
    if not os.path.isfile(tar_path):
        base["error"] = "standard bag tar missing; harvest 未导出或已被清理"
        _audit_record(package_dir, base)
        return base
    base["size_bytes"] = os.path.getsize(tar_path)

    if config is None:
        config, config_path = resolve_upload_config()
    else:
        config_path = _config_path()
    if config is None:
        base["error"] = (
            f"云端上传未配置。请设置 {_CONFIG_ENV} 指向自有云存储配置。"
        )
        _audit_record(package_dir, base)
        return base

    mode = str(config.get("mode") or "").strip()
    try:
        if mode == "oss":
            outcome = _oss_upload(tar_path, os.path.basename(tar_path),
                                  config, timeout_s, progress_cb=progress_cb,
                                  cancel_check=cancel_check, resume=resume)
            base["transport"] = "oss"
            base["remote"] = "oss://%s/%s" % (
                config.get("bucket") or "", outcome.get("oss_key") or _oss_key(config, os.path.basename(tar_path)))
        elif mode == "sts":
            # 厂商同款临时凭证：role key → sts_service_url 换一次性 OSS 凭证
            # 再直传（凭证不落盘、进程内缓存到过期前刷新）。
            auth = _fetch_sts_auth(config)
            outcome = _oss_upload(tar_path, os.path.basename(tar_path),
                                  config, timeout_s, progress_cb=progress_cb,
                                  auth=auth, cancel_check=cancel_check,
                                  resume=resume)
            base["transport"] = "sts"
            base["remote"] = "oss://%s/%s" % (
                config.get("bucket") or "", outcome.get("oss_key") or _oss_key(config, os.path.basename(tar_path)))
        elif mode in ("presigned_url", "presigned_url_template"):
            outcome = _presigned_upload(tar_path, os.path.basename(tar_path),
                                        config, timeout_s,
                                        progress_cb=progress_cb)
            base["transport"] = "presigned_url"
            base["remote"] = outcome.get("remote", "")
        elif mode == "__invalid__":
            base["error"] = "上传配置 %s 无效：%s" % (
                config_path, config.get("detail") or "")
            _audit_record(package_dir, base)
            return base
        else:
            base["error"] = ("上传配置 %s 的 mode 需要 oss / sts / "
                             "presigned_url_template" % config_path)
            _audit_record(package_dir, base)
            return base
    except ImportError:
        base["transport"] = "oss"
        base["error"] = ("oss2 未安装：pip install oss2"
                         "（OSS 直传模式的 python SDK）")
        _audit_record(package_dir, base)
        return base
    except Exception as exc:  # noqa: BLE001
        base["error"] = "upload failed: %s: %s" % (type(exc).__name__, exc)
        _audit_record(package_dir, base)
        return base

    base["ok"] = bool(outcome.get("ok"))
    base["error"] = str(outcome.get("error") or "")
    base["status"] = int(outcome.get("status") or 0)
    if outcome.get("cancelled"):
        base["cancelled"] = True
    if outcome.get("resume_state"):
        base["resume_state"] = outcome["resume_state"]
    if outcome.get("remote_url"):
        base["remote_url"] = str(outcome["remote_url"])
    _audit_record(package_dir, base)
    return base
