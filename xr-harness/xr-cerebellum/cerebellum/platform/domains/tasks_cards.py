#!/usr/bin/env python3
"""任务与卡片域（2026-09 从 server.py 平移）：

* 卡片派发：下发（/api/v1/cards/dispatch）→ 数采员确认 → 起跑三态，含派发文档状态机
  与 CARD_DISPATCH_ROOT/LOCK（随域搬：只被本域读写，铁律 3）
* 任务列表：run.json 汇总（_task_entry）、分页（_tasks_page_payload）、/tasks 与删除
* 产物：_collect_task_artifacts（录像包/轨迹/邮件等的清单）
* 卡片依赖安装：_install_card_dependencies（VLA 后端 / System 0 执行层）

函数体逐行未改；凡是要读 server 的模块级状态/工具/常量（RUNS_ROOT / _snapshot /
_recording_dir / _run_dir …）一律经 _srv() 延迟取——server 会 import 本模块，模块级
反向依赖会成环；延迟取同时保住补丁语义（测试 patch server.RUNS_ROOT / RECORDINGS_ROOT
/ GROUPS_ROOT 继续生效）。"""

import copy
import glob
import json
import os
import re
import shutil
import ssl
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs

from data_sources import data_root
import data_sources.json_store as json_store
import data_sources.task_cards as task_cards

__all__ = [
    'CARD_DISPATCH_ROOT',
    'CARD_DISPATCH_LOCK',
    '_dispatch_path',
    '_dispatch_read',
    '_dispatch_write',
    '_dispatch_public',
    '_card_run_payload',
    '_apply_card_run_defaults',
    '_dispatch_start',
    '_delete_tasks_payload',
    '_collect_task_artifacts',
    '_task_entry',
    '_tasks_page_payload',
    '_tasks_payload',
    '_install_card_dependencies',
    '_RANGE_SPEC_RE',
    '_range_bounds',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


CARD_DISPATCH_ROOT = os.environ.get(
    "CEREBELLUM_CARD_DISPATCH_ROOT",
    os.path.join(os.path.dirname(_srv().RUNS_ROOT), "card_dispatches"),
)
CARD_DISPATCH_LOCK = threading.RLock()


def _dispatch_path(dispatch_id: str) -> str:
    return os.path.join(CARD_DISPATCH_ROOT, f"{dispatch_id}.json")


def _dispatch_read(dispatch_id: str):
    if not re.match(r"^dispatch-[A-Za-z0-9_-]{8,80}$", str(dispatch_id or "")):
        return None
    return json_store.read_dict(_dispatch_path(str(dispatch_id)))


def _dispatch_write(doc: dict) -> dict:
    os.makedirs(CARD_DISPATCH_ROOT, mode=0o700, exist_ok=True)
    path = _dispatch_path(str(doc["dispatch_id"]))
    json_store.write_json(path, doc, fsync=True)
    return doc


def _dispatch_public(doc: dict) -> dict:
    """Return a redacted dispatch view; stored run payload may contain a model key."""
    return _srv()._control_public(copy.deepcopy(doc))


def _card_run_payload(card: dict, operator_id: str = "") -> dict:
    """Build the same safe run carrier used by the collector/CLI.

    This is deliberately kept server-side: dispatch callers can select a card
    but cannot inject arbitrary files or executable configuration.
    """
    non_run = {"task_id", "grounding_id", "judge_hz", "input_hz", "asr_url",
               "asr_enabled", "asr_streaming"}
    flat = {}
    for group in card.get("groups") or []:
        if isinstance(group, dict) and isinstance(group.get("params"), dict):
            flat.update(group["params"])
    payload = {k: v for k, v in flat.items()
               if k not in non_run and v not in (None, "")}
    instruction = card.get("instruction") or {}
    if instruction.get("mode") == "instruction-list":
        payload["instructions"] = list(instruction.get("steps") or [])
        task = str(instruction.get("task") or "").strip()
        if task:
            payload["task"] = task
    else:
        main = str(instruction.get("instruction") or instruction.get("task") or "").strip()
        if main:
            payload["task"] = main
        detail = str(instruction.get("detail") or "").strip()
        if detail:
            payload["detail"] = detail
    payload.update({"source": "xr-card-dispatch", "card_id": card.get("card_id")})
    if operator_id:
        payload["operator_id"] = operator_id
    return payload


def _apply_card_run_defaults(request: dict) -> dict:
    """Overlay a stored card's execution settings onto an external run request.

    ``card_id`` is a reusable configuration reference, not a request to create
    another card.  Callers may replace the card's instruction/Plan for this
    invocation while inheriting its VLA, Watcher, System 0 and safety settings.
    The returned object is still passed through the canonical ``/run`` parser,
    so all normal validation and permissions remain in force.
    """
    body = dict(request or {})
    card_id = str(body.get("card_id") or body.get("id") or "").strip()
    if not card_id:
        return body
    if not task_cards.CARD_ID_RE.match(card_id):
        # Let parse_run_request produce the established card_id validation error.
        return body
    card = task_cards.load_card(card_id)
    if card is None:
        raise ValueError(f"card not found: {card_id}")
    merged = {**_card_run_payload(card), **body, "card_id": card_id}

    # A caller-supplied instruction or queue is deliberately ephemeral.  Remove
    # the card's instruction carrier before overlaying it, otherwise a card Plan
    # would conflict with the new task under the parser's mutual-exclusion rule.
    queue = body.get("instructions")
    if queue in (None, "") and "queue" in body:
        queue = body.get("queue")
        merged["instructions"] = queue
    merged.pop("queue", None)
    if queue not in (None, ""):
        for key in ("instruction", "task", "detail"):
            merged.pop(key, None)
    elif any(str(body.get(key) or "").strip() for key in ("instruction", "task", "detail")):
        merged.pop("instructions", None)
    return merged


def _dispatch_start(doc: dict, operator_id: str = "") -> tuple[dict, int]:
    """Start a pending dispatch through the canonical legacy /run handler.

    Going through /run keeps all existing validation, robot preflight, startup
    confirmation, recording and permissions in one path while the public
    dispatch API remains a thin durable envelope.
    """
    payload = dict(doc.get("run_payload") or {})
    if operator_id:
        payload["operator_id"] = operator_id
    payload["source"] = "xr-card-dispatch"
    scheme = "https" if _srv()._tls_available() else "http"
    url = f"{scheme}://127.0.0.1:{_srv().PORT}/run"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST",
        headers={"Content-Type": "application/json", "X-Control-Actor": "operator"})
    context = ssl._create_unverified_context() if scheme == "https" else None
    try:
        with urllib.request.urlopen(request, timeout=_srv().STARTUP_TIMEOUT + 20, context=context) as response:
            body = json.loads(response.read().decode("utf-8") or "{}")
            code = int(response.status)
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:
            body = {"ok": False, "error": str(exc)}
        code = int(exc.code)
    except Exception as exc:
        return {"ok": False, "error": f"dispatch start failed: {type(exc).__name__}: {exc}",
                "retryable": True}, 503
    return body, code


def _delete_tasks_payload(task_ids):
    """POST /tasks/delete：永久删除任务历史工件——run 目录（run.json/vla.log/
    watcher.log/exit.json）、回放包目录（录像 + manifest + 厂商 bags 队列）与
    旧版 /tmp 日志兜底；组注册表同步摘名。运行中的任务拒绝（WebUI 复选框已禁，
    服务端是权威护栏——误删活任务的代价是机器人现场失控）。返回 WebUI 已解析
    的 {deleted, skipped:[{task_id, reason}]} 契约；删除属幂等清理，单条失败只
    进 skipped 不拖垮整批。mail outbox 是跨组件字节游标账本，不随历史 GC。"""
    active = _srv()._snapshot()["active_task_id"]
    deleted = []
    skipped = []
    for task_id in task_ids:
        if not _srv()._valid_task_id(task_id):
            skipped.append({"task_id": str(task_id), "reason": "task_id 不合法"})
            continue
        if task_id == active:
            skipped.append({"task_id": task_id, "reason": "任务正在运行中"})
            continue
        dirs = [
            path for path in (_srv()._run_dir(task_id), _srv()._recording_dir(task_id))
            if os.path.isdir(path)
        ]
        legacy = [
            path for path in (
                os.path.join(data_root.LEGACY_TASK_LOG_ROOT, f"vla_run_{task_id}.log"),
                os.path.join(data_root.LEGACY_TASK_LOG_ROOT, f"vla_watch_{task_id}.log"),
                os.path.join(data_root.LEGACY_TASK_LOG_ROOT, f"vla_exit_{task_id}.json"),
            ) if os.path.exists(path)
        ]
        if not dirs and not legacy:
            skipped.append({"task_id": task_id, "reason": "没有可删除的记录（不存在或已删除）"})
            continue
        error = None
        for path in legacy:
            try:
                os.remove(path)
            except OSError as exc:
                error = exc
        for path in dirs:
            try:
                shutil.rmtree(path)
            except OSError as exc:
                error = exc
        if error is not None:
            skipped.append({"task_id": task_id, "reason": f"删除失败：{error}"})
            continue
        _srv()._TASK_GENERATIONS.pop(task_id, None)
        _srv()._group_detach(task_id)
        deleted.append(task_id)
    if deleted:
        # 删掉的条目别在扫描缓存里活到 TTL 之后：操作员点完删除，下一次刷新
        # 必须已经看不到它（TTL 只是给轮询省盘，不是给交互看陈旧数据）。
        _invalidate_tasks_sweep()
    return {"ok": True, "deleted": deleted, "skipped": skipped}, 200


def _collect_task_artifacts():
    """Scan run dirs / legacy /tmp logs / recording manifests into
    {task_id: {kind: {size, mtime}}}. Metadata-free: callers sort by mtime and
    only read run.json for the tasks they actually return."""
    collected = {}

    def put(task_id, path, kind):
        try:
            st = os.stat(path)
        except OSError:
            return
        info = {"size": st.st_size, "mtime": st.st_mtime}
        existing = collected.setdefault(task_id, {}).get(kind)
        # The run-dir layout wins over a legacy /tmp file of the same stream unless an
        # already-collected entry is newer.
        if existing is None or existing["mtime"] < info["mtime"]:
            collected[task_id][kind] = info

    for entry_name in glob.glob(os.path.join(_srv().RUNS_ROOT, "*", "vla.log")) + glob.glob(
        os.path.join(_srv().RUNS_ROOT, "*", "watcher.log")
    ):
        task_id = os.path.basename(os.path.dirname(entry_name))
        if not _srv()._valid_task_id(task_id):
            continue
        put(task_id, entry_name, "vla" if entry_name.endswith("vla.log") else "watch")
    for kind, basename in (("vla", "vla_run_"), ("watch", "vla_watch_")):
        prefix = os.path.join(data_root.LEGACY_TASK_LOG_ROOT, basename)
        for path in glob.glob(prefix + "*.log"):
            task_id = path[len(prefix):-len(".log")]
            if not _srv()._valid_task_id(task_id):
                continue
            put(task_id, path, kind)
    for path in glob.glob(os.path.join(_srv().RECORDINGS_ROOT, "*", "manifest.json")):
        task_id = os.path.basename(os.path.dirname(path))
        if not _srv()._valid_task_id(task_id):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        collected.setdefault(task_id, {})["recording_manifest"] = {
            "size": st.st_size, "mtime": st.st_mtime
        }
    return collected


# 录制包总字节的进程内缓存：终态包落盘后不再变，补算一次终身复用；
# 活动 run 的包还在长个（帧持续落盘/收尾编码），每次现算——至多一个，
# 代价封顶没问题。长尾历史只按页取（_task_entry 只伺候返回行），缓存体量
# 随手封顶清防空转。
_PACKAGE_BYTES_CACHE = {}
_PACKAGE_BYTES_CACHE_MAX = 2048


def _package_bytes(manifest, package_dir, task_id, active):
    """录制包目录总字节（含 zip）：新包 manifest.finalize 已落 package_bytes
    直接取；旧包无此键 → 走一遍目录补算，终态包按 task_id 缓存复用。"""
    value = manifest.get("package_bytes")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if task_id != active and task_id in _PACKAGE_BYTES_CACHE:
        return _PACKAGE_BYTES_CACHE[task_id]
    total = 0
    for root, _dirs, files in os.walk(package_dir):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                # 收割/编码进行中的瞬态文件来去的正常——跳过，下次刷新自会补齐。
                continue
    if task_id != active:
        if len(_PACKAGE_BYTES_CACHE) >= _PACKAGE_BYTES_CACHE_MAX:
            _PACKAGE_BYTES_CACHE.clear()
        _PACKAGE_BYTES_CACHE[task_id] = total
    return total


# 任务行元数据缓存（2026-09-16 翻页提速 + 全库排序）：
# _task_entry 的成本 = run.json 读 + manifest 读 + verdict 尾读 + 旧包
# package_bytes 目录走查——页大小 30 × 4s 轮询 × 每次翻页都在重付。本缓存
# 以 (run.json mtime, manifest mtime, 各工件 mtime, active) 为签名，签名
# 不变直接回旧条目；run.json/manifest 任一落盘（收割/判定/收尾推进）自动
# 失效。进程序内缓存（重启首刷暖一次），删除的 task 不再被 collected 枚举、
# 缓存项自然不可达。
_TASK_ENTRY_CACHE: dict = {}
_TASK_ENTRY_CACHE_LOCK = threading.Lock()

# 目录扫描 + mtime 排名的短 TTL 缓存（2026-09-17 现场：任务历史每次刷新都卡）。
#
# 现场证据（平台自己的 http-timing.jsonl）：`/tasks` 稳态 p95 43 ms，但**尾部**
# 有 16.3 s / 12.3 s / 4.0 s 的单条；同一秒里 `/state`（14.5 s）、`/mail`（1.7 s）
# 也一起慢——说明不是 /tasks 自己的算法，而是**这台上这台时刻什么都慢**（宿主
# 12 核 load 12–16、swap 用满，收尾/录制在写盘）。`_collect_task_artifacts()` 每次
# 请求都 glob+stat 全库（2N+ 次系统调用 + 1 次 recordings 走查），正好是把
# "偶发的磁盘/调度停顿"直接暴露给操作员的那一步。
#
# 所以：**交互请求不再摸盘**。扫描结果与排名一起按短 TTL 缓存（默认 1.0 s，
# 站点可用 CEREBELLUM_TASKS_SWEEP_TTL_S 调），TTL 远小于页面 4 s 轮询 ⇒ 用户
# 看不到陈旧；运行中任务的 mtime 推进最迟 1 s 后反映（本来也要等下一拍轮询）。
# 每条任务的元数据仍走 `_cached_task_entry`（按 run.json/manifest mtime 签名），
# 所以"某个任务的判定/收割落盘"依旧是**立刻**可见，不受这个 TTL 影响。
_TASKS_SWEEP_TTL_S = max(0.0, float(os.environ.get("CEREBELLUM_TASKS_SWEEP_TTL_S", "1.0")))
_TASKS_SWEEP: dict = {"at": 0.0, "sig": None, "collected": None, "ranked": None}
_TASKS_SWEEP_LOCK = threading.RLock()


def _invalidate_tasks_sweep() -> None:
    """让下一次 `/tasks` 重新扫盘（删除/新建任务后调用，不等 TTL）。"""
    with _TASKS_SWEEP_LOCK:
        _TASKS_SWEEP.update({"at": 0.0, "sig": None, "collected": None, "ranked": None})


def _sweep_signature() -> tuple:
    """缓存身份：两个根的路径 + **它们自己的 mtime**。

    根目录 mtime 变化 = 有任务被创建/删除（新增一个 run 目录、收尾包落地、
    手工清理）⇒ 立刻失效，用户看不到"刚跑完的任务没出现在历史里"。而根目录
    内部的**文件**追加（运行中任务的 vla.log 长大）不动根 mtime ⇒ 那部分由
    TTL 兜（≤1 s，页面本来 4 s 才轮询一次），换来的是一次请求**零扫盘**。

    路径也进身份：生产里两个根是启动常量，但测试按类重定向它们（同一个已
    import 的 server 模块），缓存若不认根就会把上一个临时目录的结果端给下一个。
    """
    def _mtime_ns(path):
        try:
            return os.stat(path).st_mtime_ns
        except OSError:
            return None

    return (str(_srv().RUNS_ROOT), _mtime_ns(_srv().RUNS_ROOT),
            str(_srv().RECORDINGS_ROOT), _mtime_ns(_srv().RECORDINGS_ROOT))


def _sweep_and_rank():
    """`(collected, ranked)`：带短 TTL 缓存的目录扫描 + mtime 排名。

    返回的 `collected` 是**共享对象**，调用方只读（分页管线只读取每条的
    kind/size/mtime，不写回）。
    """
    sig = _sweep_signature()
    now = time.monotonic()
    with _TASKS_SWEEP_LOCK:
        cached = _TASKS_SWEEP["collected"]
        if (cached is not None and _TASKS_SWEEP["sig"] == sig
                and now - _TASKS_SWEEP["at"] < _TASKS_SWEEP_TTL_S):
            return _TASKS_SWEEP["collected"], _TASKS_SWEEP["ranked"]
    collected = _collect_task_artifacts()
    ranked = sorted(
        collected.items(),
        key=lambda kv: max((i["mtime"] for i in kv[1].values()), default=None) or 0,
        reverse=True,
    )
    with _TASKS_SWEEP_LOCK:
        _TASKS_SWEEP.update({"at": time.monotonic(), "sig": sig,
                             "collected": collected, "ranked": ranked})
    return collected, ranked


def _cached_task_entry(task_id, entry, active):
    def _mtime_ns(path):
        try:
            return os.stat(path).st_mtime_ns
        except OSError:
            return None

    run_sig = _mtime_ns(_srv()._run_file(task_id, "run.json"))
    man_sig = _mtime_ns(os.path.join(_srv()._recording_dir(task_id), "manifest.json"))
    artifacts_sig = tuple(sorted(
        (kind, info["mtime"]) for kind, info in (entry or {}).items()))
    sig = (run_sig, man_sig, artifacts_sig, task_id == active)
    with _TASK_ENTRY_CACHE_LOCK:
        hit = _TASK_ENTRY_CACHE.get(task_id)
        if hit is not None and hit["sig"] == sig:
            return hit["entry"]
    item = _task_entry(task_id, entry, active)
    with _TASK_ENTRY_CACHE_LOCK:
        _TASK_ENTRY_CACHE[task_id] = {"sig": sig, "entry": item}
    return item


# 列排序键（2026-09-16 用户定调：全库排序而非当前页）。updated 沿用 mtime
# 排名零读盘；其余键首次排序会暖全量缓存（一次 N×run.json/manifest 读），
# 之后 4s 轮询/翻页全部走缓存。组行聚合：字节列=成员求和、时间列=最新成员、
# verdict=组内任一终判、task_id=组名。
_SORT_KEYS = ("updated", "task_id", "verdict", "vla", "watch", "package", "duration")
_SORT_DEFAULT_ASC = {"task_id", "verdict"}

# 历史筛选（2026-09-16 用户定调：筛出「所有已上传的」一键删）：
# upload 词表（done=已上传 / none=从未上传 / pending / uploading / failed /
# held=已取消扣住）；all_ids 返回的命中 id 封顶——防误操作半径可审。
_UPLOAD_FILTERS = ("done", "none", "pending", "uploading", "failed", "held")
_ALL_IDS_CAP = 5000


def _row_sort_value(row, key, entry_of):
    """row: _tasks_page_payload 的顶层行；entry_of(task_id) → 缓存的完整条目。"""
    if key == "updated":
        return row["updated_at"] or 0
    task_ids = (row["member_ids"] if row["kind"] == "group"
                else [row["task_id"]])
    entries = [entry_of(t) for t in task_ids]
    if key == "task_id":
        return row.get("name") or row.get("task_id") or ""
    if key == "verdict":
        return 1 if any(e.get("verdict") for e in entries) else 0
    if key == "vla":
        return sum((e.get("vla") or {}).get("size") or 0 for e in entries)
    if key == "watch":
        return sum((e.get("watch") or {}).get("size") or 0 for e in entries)
    if key == "package":
        return sum((e.get("recording") or {}).get("package_bytes") or 0
                   for e in entries)
    if key == "duration":
        return max((e.get("duration_s") or 0) for e in entries)
    return 0


def _task_entry(task_id, entry, active):
    """Full /tasks row for one task: run.json metadata + verdict + recording
    manifest. Costs up to 2 file tails + 2 json reads — reserved for tasks the
    caller actually returns."""
    meta = json_store.read_dict(_srv()._run_file(task_id, "run.json")) if os.path.isdir(_srv()._run_dir(task_id)) else None
    detail = meta or {}
    item = {
        "task_id": task_id,
        "active": task_id == active,
        "vla": entry.get("vla"),
        "watch": entry.get("watch"),
        # run.json metadata surfaces the who/what directly — instruction, mode and
        # the recorded verdict — so testers can list + compare runs without tailing logs.
        "instruction": detail.get("detail") or detail.get("instruction") or detail.get("task"),
        # §4.2 指令清单：逐步原始文本（单指令 run 为 None，消费方据此渲染 N 步）。
        "instructions": detail.get("instructions"),
        "task": detail.get("task") or None,
        "run_mode": detail.get("run_mode") or ("joint" if (entry.get("vla") and entry.get("watch")) else None),
        "watcher_type": detail.get("watcher_type"),
        "watcher_scheme": detail.get("watcher_scheme") or (
            "link" if detail.get("watcher_type") == "vlm" else
            "human" if detail.get("watcher_type") == "human" else None
        ),
        "watcher_state": detail.get("watcher_state"),
        "watcher_progress": detail.get("watcher_progress"),
        "watcher_backend": detail.get("watcher_backend"),
        "source": detail.get("source"),
        "group_id": detail.get("group_id"),
        "group_name": detail.get("group_name"),
        # 数采溯源对（批次 3b）：数采操作台按 card_id 过滤自己的历史；
        # operator_id 供回放/审计署名。None = 非卡片 run（旧条目缺键同义）。
        "card_id": detail.get("card_id"),
        "operator_id": detail.get("operator_id"),
        "grounding_id": detail.get("grounding_id"),
        "started_at": detail.get("started_at"),
        "duration_s": detail.get("duration_s"),
        "loop_rc": detail.get("loop_rc"),
        "updated_at": max((i["mtime"] for i in entry.values()), default=None),
    }
    # The verdict costs a metadata read or a file tail per task — only pay it for the
    # entries actually returned (a long-lived box may hold far more logs than the cap).
    recorded_verdict = (meta or {}).get("verdict")
    if recorded_verdict:
        item["verdict"] = recorded_verdict
    else:
        item["verdict"] = _srv()._watch_verdict(task_id) if entry.get("watch") else None
    package_dir = _srv()._recording_dir(task_id)
    manifest = json_store.read_dict(os.path.join(package_dir, "manifest.json"))
    if manifest:
        item["recording"] = {
            "status": manifest.get("status"),
            "duration_s": manifest.get("duration_s"),
            "record_video": bool(manifest.get("record_video")),
            "samples": (manifest.get("replay") or {}).get("samples", 0),
            "videos": sorted((manifest.get("videos") or {}).keys()),
            # 编码失败（如镜像没带 cv2）但源帧还在盘上：可补编一次。
            # 任务历史据此把「编码失败」显示成可点的补编入口。
            "video_retryable": bool(_srv()._recording_video_retryable(manifest)),
            # 包大小（任务历史「包大小」列）：新包读 finalize 落盘值，旧包补算。
            "package_bytes": _package_bytes(manifest, package_dir, task_id, active),
            "manifest_url": f"/recordings/{task_id}/manifest",
            "download_url": f"/recordings/{task_id}/download",
        }
    else:
        item["recording"] = None
    return item


def _task_matcher(collected, active, _qs_str, groups):
    """历史筛选谓词工厂（2026-09-16 用户定调）：无筛选参数 → None（零成本
    直通，全库元数据缓存不暖）；任一筛选存在 → 返回 pred(task_id)。

    - upload：与自研上传队列按 task_id join（held 是独立于 state 的「人工
      扣住」位）；队列面故障 = 状态未知、一律当从未上传（none 仍可筛出）。
    - watcher/card_id/operator：取 _cached_task_entry（持久缓存——谓词扫过
      全库即暖，与全库排序同款一次性成本）；值 none = 该字段为空的任务
      （非卡片 run / 未署名 run）。"""
    want_upload = _qs_str("upload", "") if _qs_str("upload", "") in _UPLOAD_FILTERS else ""
    want_watcher = _qs_str("watcher", "")
    want_card = _qs_str("card_id", "")
    want_operator = _qs_str("operator", "")
    terms = _qs_str("q", "")[:160].casefold().split()
    if not any((want_upload, want_watcher, want_card, want_operator, terms)):
        return None
    group_names = {member: group.get("name") for group in groups
                   for member in group["members"]} if terms else {}
    upload_by_task = {}
    if want_upload:
        try:
            import upload_queue as _uq
            for item in _uq.default_queue().status().get("items") or []:
                task_id = item.get("task_id")
                if not task_id:
                    continue
                prev = upload_by_task.get(task_id)
                # 同任务多条记录（重传/重入队）：活动态优先于终态显现。
                if prev is None or _upload_filter_rank(item) < _upload_filter_rank(prev):
                    upload_by_task[task_id] = item
        except Exception:  # noqa: BLE001 - 队列读取故障不击垮历史列表
            upload_by_task = {}

    def _entry(task_id):
        return _cached_task_entry(task_id, collected.get(task_id) or {}, active)

    def pred(task_id):
        if want_upload:
            rec = upload_by_task.get(task_id)
            state = str((rec or {}).get("state") or "")
            held = bool((rec or {}).get("held"))
            matched = {
                "done": state == "done",
                "none": rec is None,
                "pending": state == "pending" and not held,
                "uploading": state == "uploading",
                "failed": state == "failed",
                "held": held,
            }.get(want_upload, True)
            if not matched:
                return False
        entry = _entry(task_id) if want_watcher or want_card or want_operator or terms else {}
        for field, wanted in (("watcher_type", want_watcher), ("card_id", want_card),
                              ("operator_id", want_operator)):
            if not wanted:
                continue
            value = str(entry.get(field) or "")
            if (bool(value) if wanted == "none" else value != wanted):
                return False
        if terms:
            steps = entry.get("instructions")
            fields = [task_id, entry.get("instruction"), entry.get("task"),
                      group_names.get(task_id) or entry.get("group_name")]
            if isinstance(steps, list):
                fields.extend(steps)
            haystack = "\n".join(value for value in fields if isinstance(value, str)).casefold()
            return all(term in haystack for term in terms)
        return True

    return pred


def _upload_filter_rank(item):
    """同任务多上传记录的显现优先级（小者胜）：在传 > 排队 > 失败 > 完成。"""
    return {"uploading": 0, "pending": 1, "failed": 2}.get(
        str(item.get("state") or ""), 3)


def _tasks_page_payload(ranked, collected, active, qs):
    """/tasks?offset=&limit= 行级分页：顶层行（组行算 1 条且永不被拆页）按
    updated_at 倒序切片，{rows, total_rows, total_tasks}。

    组成员关系取组注册表（canonical；型如 _group_attach 崩溃窗内孤儿 run.json
    的 group_id 不回读拼组——读全体 run.json 的代价正是本端点要避开的）。
    组员条目只在所属组落进本页时才付 run.json/verdict 的读盘成本；组员顺序
    按 started_at 升序（后台故事线正序），与 WebUI 原客户端拼组语义一致。

    筛选（_task_matcher，2026-09-16）：upload/watcher/card_id/operator/q 任一
    存在即全库过滤——组行按「成员只剩命中者」显示（未命中组员不外溢成独立
    行），total_rows 为过滤后行数。all_ids=1 短路回「全部命中任务 id」
    （排除 active，封顶 _ALL_IDS_CAP）供前端「全选当前筛选 → 一键删除」。"""
    def _parse_int(name, default):
        try:
            return max(0, int(str(qs.get(name, [""])[0] or "")))
        except (TypeError, ValueError):
            return default

    def _qs_str(name, default):
        try:
            value = str(qs.get(name, [""])[0] or "").strip()
        except (TypeError, IndexError):
            value = ""
        return value or default
    offset = _parse_int("offset", 0)
    limit = _parse_int("limit", _srv().TASKS_LIST_CAP)
    limit = min(limit, _srv().TASKS_PAGE_LIMIT_MAX) if limit > 0 else _srv().TASKS_LIST_CAP
    groups = (list(_srv()._group_registry_entries())
              if _qs_str("q", "") or _qs_str("all_ids", "") not in ("1", "true") else [])
    pred = _task_matcher(collected, active, _qs_str, groups)
    if _qs_str("all_ids", "") in ("1", "true"):
        matching = [task_id for task_id, _entry in ranked
                    if task_id != active and (pred is None or pred(task_id))]
        return {"ids": matching[:_ALL_IDS_CAP], "matched": len(matching),
                "truncated": len(matching) > _ALL_IDS_CAP,
                "rows": [], "total_rows": len(matching),
                "total_tasks": len(collected)}
    mtime_of = {
        task_id: max((i["mtime"] for i in entry.values()), default=None) or 0
        for task_id, entry in ranked
    }
    rows = []
    claimed = set()
    for group in groups:
        all_members = [m for m in group["members"]
                       if m in collected and m not in claimed]
        if not all_members:
            continue
        # 先全量占位（筛选下未命中组员也不外溢成独立行），再按筛选收窄
        # 显示成员；组行只在本页故事线仍在（≥1 命中成员）时出现。
        claimed.update(all_members)
        members = [m for m in all_members if pred is None or pred(m)]
        if not members:
            continue
        rows.append({
            "kind": "group",
            "group_id": group["group_id"],
            "name": group["name"],
            "closed": bool(group.get("closed_at")),
            "created_at": group.get("created_at"),
            "updated_at": max(mtime_of[m] for m in members),
            "member_ids": members,
        })
    for task_id, _entry in ranked:
        if task_id not in claimed and (pred is None or pred(task_id)):
            rows.append({"kind": "task", "task_id": task_id, "updated_at": mtime_of[task_id]})
    # 全库排序（2026-09-16）：sort 键在 _SORT_KEYS 白名单内才生效（缺省沿
    # 用 updated_at 倒序 = mtime 排名，零读盘）。非 updated 键经缓存条目取值
    # ——首刷暖缓存，此后翻页/轮询零读盘。
    sort_key = _qs_str("sort", "updated")
    if sort_key not in _SORT_KEYS:
        sort_key = "updated"
    order = _qs_str("order", "asc" if sort_key in _SORT_DEFAULT_ASC else "desc")
    if sort_key == "updated":
        rows.sort(key=lambda row: row["updated_at"], reverse=order == "desc")
    else:
        def _entry_of(task_id):
            return _cached_task_entry(task_id, collected.get(task_id) or {}, active)

        rows.sort(key=lambda row: _row_sort_value(row, sort_key, _entry_of),
                  reverse=order == "desc")
    out_rows = []
    for row in rows[offset:offset + limit]:
        if row["kind"] == "task":
            out_rows.append({
                "kind": "task",
                "task": _cached_task_entry(row["task_id"], collected[row["task_id"]], active),
            })
        else:
            members = [
                _cached_task_entry(task_id, collected[task_id], active)
                for task_id in row["member_ids"]
            ]
            # 组内是时间正序的故事线；started_at 缺失时按日志 mtime 兜底。
            members.sort(key=lambda e: (e.get("started_at") or e.get("updated_at") or 0))
            out_rows.append({
                "kind": "group",
                "group_id": row["group_id"],
                "name": row["name"],
                "closed": row["closed"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "tasks": members,
            })
    out = {"rows": out_rows, "total_rows": len(rows),
           "total_tasks": len(collected)}
    if pred is not None and not _qs_str("q", ""):
        # 筛选激活时的选项浮层数据（全库条目已被谓词暖过，distinct 零读盘）：
        # 执行人下拉的可选值。卡片/ watcher 词表前端另有来源（/cards 与枚举）。
        out["filter_options"] = {"operators": sorted({
            str(_cached_task_entry(t, collected.get(t) or {}, active)
                .get("operator_id") or "")
            for t, _e in ranked} - {""})}
    return out


def _tasks_payload(query=""):
    """Recent tasks reconstructed from the categorized run dirs (_srv().RUNS_ROOT/<task_id>/,
    run.json preferred for metadata) with legacy /tmp/vla_{run,watch}_*.log merged in
    (runs from older server versions stay listed). Newest first. `active` pins
    the one task the cerebellum is running right now.

    两种形态：无查询参数 = 旧契约（截断到 _srv().TASKS_LIST_CAP 最新条 + total 全量数）；
    ?offset=&limit= 或任一筛选参数（upload/watcher/card_id/operator/q/all_ids）
    = 行级分页管线（_tasks_page_payload，翻页不再受 cap 限——「更早历史需先
    删近期」的工作就此退役）。"""
    collected, ranked = _sweep_and_rank()
    active = _srv()._snapshot()["active_task_id"]
    # 【卡顿修复(2026-08 审计)】排序/截断只需要日志文件的 mtime——先不读任何
    # run.json。此前对【全部】历史任务各读一次 run.json 填 meta，排序截断到
    # cap 后又把同一批 run.json 再读一遍取 verdict：长寿命机器上每次 /tasks
    # 都要成百上千次读盘，而真正会被返回的只有前 _srv().TASKS_LIST_CAP 条。现在
    # 只按 mtime 排序截断，幸存条目各读一次 run.json 同时填 meta 字段与
    # verdict（读盘从 2N+cap 降到 cap），响应 JSON 形状不变。
    # 【卡顿修复(2026-09-17 现场)】扫描与排名本身也进了短 TTL 缓存
    # （`_sweep_and_rank`）：4 s 轮询不再每次 glob/stat 全库，交互请求不摸盘。
    qs = parse_qs(query)
    # 分页参数或任一筛选参数（upload/watcher/card_id/operator/q/all_ids）都进
    # 行级分页管线——仅仅发送筛选即视为新契约请求（旧客户端从不发这些键）。
    if ("offset" in qs or "limit" in qs or "all_ids" in qs
            or "upload" in qs or "watcher" in qs
            or "card_id" in qs or "operator" in qs or "q" in qs):
        return _tasks_page_payload(ranked, collected, active, qs)
    items = [_cached_task_entry(task_id, entry, active)
             for task_id, entry in ranked[:_srv().TASKS_LIST_CAP]]
    # total 是截断前的全量历史数：长寿命量测机会攒几千条 run，只回最近
    # _srv().TASKS_LIST_CAP 条是刻意取舍；但客户端因此分不清「只有 50 条」与「删完
    # 被老条目回填」——如实回总数，页面才能把删除生效与上限回填区分开。
    return {"tasks": items, "total": len(collected)}


def _install_card_dependencies(card, *, apply_platform_defaults=True):
    """安装卡片依赖并应用显式平台默认，返回 runtime 溯源段。

    卡片文本是可跨机器复制的完整定义；落库前必须把其中的 VLA 后端注册到本机，
    并把 groups 中携带的 settings=True 参数写入目标机默认，否则执行模式只会
    显示“已导入”却在发车时才失败。未出现在卡片里的设置不改。
    """
    # The workbench prepares a card without publishing its defaults or selecting
    # hardware. Legacy API callers retain explicit deployment/import semantics.
    if not apply_platform_defaults:
        runtime = {"platform_defaults_deferred": True,
                   "platform_settings_applied": [], "system0_installed": None}
        vla_def = card.get("vla_backend_def")
        if isinstance(vla_def, dict):
            runtime["vla_backend_installed"] = _srv()._upsert_vla_backend(dict(vla_def)).get("id")
        return runtime
    # Preflight the independent System 0 group before installing watcher/VLA
    # dependencies. This keeps a bad hardware profile from leaving a half-
    # installed card behind.
    for group in card.get("groups") or []:
        if (not isinstance(group, dict)
                or str(group.get("panel") or "").strip().lower()
                not in {"system0", "system0执行层"}):
            continue
        params = group.get("params")
        params = params if isinstance(params, dict) else {}
        selected = str(params.get("system0") or "").strip()
        if selected and selected not in _srv().SYSTEM0_BY_ID:
            raise ValueError(f"system0 组安装失败：unknown system0: {selected}")
        gripper = params.get("gripper_reverse")
        if gripper is not None and not isinstance(gripper, bool):
            raise ValueError("system0 组 gripper_reverse 需为布尔")
        break

    runtime = {}
    vla_def = card.get("vla_backend_def")
    if isinstance(vla_def, dict):
        runtime["vla_backend_installed"] = _srv()._upsert_vla_backend(dict(vla_def)).get("id")
    # System 0 执行层组（panel=="system0" 的免注册表透传口子，这里是唯一
    # 消费点）：执行层选择/夹爪方向随卡安装，保证卡片换机后确实配置到位。
    # 复用 POST /system0 的同一内部实现，含执行层 id 校验与原子落盘；未知
    # 执行层会像 VLA/Watcher 依赖失败一样拒绝整张卡，不留下半成品。
    # master_follow 是真实 /run 参数，不在安装侧改平台默认，发车时逐轮生效。
    for group in card.get("groups") or []:
        if (not isinstance(group, dict)
                or str(group.get("panel") or "").strip().lower()
                not in {"system0", "system0执行层"}):
            continue
        params = group.get("params")
        params = params if isinstance(params, dict) else {}
        selected = str(params.get("system0") or "").strip()
        gripper = params.get("gripper_reverse")
        if selected or gripper is not None:
            target = selected or _srv()._system0_selected_id()
            current = _srv()._system0_selected_id()
            profile = _srv().SYSTEM0_BY_ID.get(target) or {}
            registry_connection = _srv().SYSTEM0_REGISTRY.connections.get(target) or {}
            live_connection = profile.get("connection") or {}
            record = dict(getattr(_srv(), "_system0", {}) or {})
            # Loading a card that names the already-active, validated RAP
            # provider must not dismantle the live observation/command data
            # plane and re-run Describe.  That reload used to retire the current
            # device first, so a card save could surface a transient
            # ObservationError/503 even though the endpoint never changed.
            # A different machine still goes through the full activation path.
            provider_error = None
            checker = getattr(_srv().SYSTEM0_REGISTRY,
                              "provider_selection_error", None)
            if callable(checker):
                provider_error = checker(record)
            owned = getattr(_srv().SYSTEM0_REGISTRY, "is_provider_owned", None)
            is_provider = bool(owned(target)) if callable(owned) else False
            current_reverse = bool(record.get("gripper_reverse", False))
            same_live = bool(
                target == current
                and (gripper is None or gripper == current_reverse)
                and profile.get("descriptor_source") == "adapter"
                and not profile.get("discovery_error")
                and live_connection.get("configured")
                and live_connection.get("motion_addr")
                and registry_connection.get("motion_addr") == live_connection.get("motion_addr")
                and not provider_error
                and (not is_provider or isinstance(record.get("provider"), dict)))
            if same_live:
                # No execution configuration changes: reuse the live binding.
                payload, code = _srv()._system0_snapshot(), 200
            else:
                # Any actual change (including gripper polarity) must use the
                # full activation path so its run/teleop/replay ownership and
                # busy guards are enforced.  Pin the current scene when the id
                # itself did not change: a card that omits a scene must never
                # select another one as a side effect.
                kwargs = ({'scene': _srv()._system0_selected_scene(target)}
                          if target == current else {})
                payload, code = _srv()._system0_save_payload(
                    target, gripper, **kwargs)
            if code != 200:
                raise ValueError("system0 组安装失败：" + str(payload.get("error")))
            runtime["system0_installed"] = {
                "selected": payload.get("selected", target),
                "gripper_reverse": payload.get("gripper_reverse", gripper),
                "reused_live_binding": same_live,
            }
        break
    # A task card is a portable deployment artifact, not merely a run preset.
    # Apply only the platform defaults explicitly carried by its groups.  An
    # omitted key means "keep this machine's value"; it must not be filled from
    # a local snapshot during import.  Secret fields (for example
    # ``vlm_api_key``) are not in _srv().SETTINGS_KEYS and therefore never enter the
    # persistent settings ledger.
    settings_payload = {}
    for group in card.get("groups") or []:
        if not isinstance(group, dict):
            continue
        params = group.get("params")
        if not isinstance(params, dict):
            continue
        for key, value in params.items():
            if key in _srv().SETTINGS_KEYS and value not in (None, ""):
                settings_payload[key] = value
    if settings_payload:
        payload, code = _srv()._post_settings(settings_payload)
        if code != 200:
            detail = payload.get("error") if isinstance(payload, dict) else payload
            raise ValueError("平台默认配置安装失败：" + str(detail or "未知原因"))
        # Runtime is server-only (task_cards.export_text strips it), so record
        # exactly which non-secret settings were applied without echoing values.
        runtime["platform_settings_applied"] = sorted(settings_payload)
    return runtime


# 录制资产的只读取 allowlist（_JUDGE_FRAME_RE/_judge_frame_asset/
# _recording_asset/_recording_timeline——watcher.log 逐行解析回放时间线，
# phase 集合含 Batch 3 的 watcher_candidate）已平移 recordings.py（Step 4/4
# 拆分）。do_GET 的四态资产分发（200 全量 / 206 单区间 Range / 416 越界 /
# 404）留在 handler，经顶部 import 别名调用上述 helpers。

# Range 头单区间解析（<video> 拖进度条 / 按时间点 seek 的硬前置：浏览器靠
# 206 部分内容精确定位，没有它只能从文件头整段缓冲）。只认单区间；多区间
# （逗号分隔）与任何畸形头按 RFC 9110 的宽松路线整体忽略——回落 200 全量，
# 绝不因坏头 5xx。zip 下载 / 判定帧 / 静态文件共用同一分发，行为一致。
_RANGE_SPEC_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _range_bounds(value, size):
    """把 Range 头解析成闭区间，返回三态：
    (start, end) —— 合法区间（end 已钳到 size-1），应答 206；
    None         —— 畸形/多区间/区间倒挂（end<start）/两端皆空（``bytes=-``），
                    RFC 允许忽略 Range，走 200 全量；
    False        —— 不可满足（start>=size、后缀长度 0 或空文件），应答 416。"""
    if not value:
        return None
    match = _RANGE_SPEC_RE.match(value.strip())
    if not match or not (match.group(1) or match.group(2)):
        return None  # 畸形（含逗号多区间，正则整体不匹配）与 bytes=- 空区间
    first, last = match.group(1), match.group(2)
    if not first:
        # 后缀形 bytes=-N：文件末尾 N 字节；N=0 按 RFC 属不可满足（416）。
        suffix = int(last)
        if suffix == 0 or size == 0:
            return False
        return max(0, size - suffix), size - 1
    start = int(first)
    if start >= size:
        return False  # 起点越过文件尾：416 + Content-Range: bytes */size
    end = int(last) if last else size - 1  # end 缺省 = 到文件尾
    if end < start:
        return None  # 倒挂区间是非法 spec：整个 Range 头按畸形忽略
    return start, min(end, size - 1)
