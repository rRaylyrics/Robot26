"""大脑权威长期记忆的小脑副本桥（§分层模型，Step 4/4 从 server.py 平移拆出）。

职责边界（行为与 wire 协议零变化）：
- 本模块只管「桥文件」这一份磁盘形状知识：<LONG_MEMORY_ROOT>/<scope>.txt（正文
  全量）+ <scope>.meta.json（{"seq","updated_by","updated_at"}）+ <scope>.lock
  （flock 互斥）。scope = L2/L3 长程任务 id（白名单校验复用 run_request 的
  _valid_memory_scope，与 /run、/memory 端点同一份规则）。
- 读侧：memory_long_snapshot(scope)——副本读取视图，大脑尚未发过更新时
  text=""、seq=0；GET /memory/long 与护航测试直接调它。
- 写侧：唯一入口是 memory_long_mail(req)——校验并应用一封 brain -> cerebellum
  的 long_memory_update 邮件（seq 续递增、所有权固定为 brain）；POST /mail 的
  event=long_memory_update 分支直接调它。小脑自身的 K3/judge 绝不生成、合并或
  覆盖这份副本，只读。
- 拉起侧：memory_long_touch(scope)——/run 拉起子进程前确保桥文件存在（不动
  已有内容/版本），watcher/外挂记忆 lane 启动即读。
- flock + 原子读写原语不在本模块：memory_lane.bridge_read / bridge_write 是
  与 K3 记忆 lane 共用的同一份文件名约定与原语（server 侧历史名
  _long_bridge_read/_long_bridge_write 曾是 server 的 import 别名，现随迁移
  改由本模块直接依赖）。

迁移来源（server.py 2026-08 拆分盘点，符号 → 本模块，历史名原样保留）：
- LONG_MEMORY_ROOT / MEMORY_LONG_TEXT_MAX → 同名常量。LONG_MEMORY_ROOT 在
  server 侧曾是 os.path.join(RUNS_ROOT, "long_memory")；本模块与 run_request
  同款约定独立读取同一 CEREBELLUM_RUNS_ROOT env（两侧 import 时求值、运行期
  无人重绑；单测隔离落盘路径直接重绑本模块的 LONG_MEMORY_ROOT）。
- _memory_long_paths / _memory_long_touch / _memory_long_snapshot /
  _memory_long_write / _memory_long_mail → 同名（逐字平移）。

本模块不 import server（严禁循环依赖）。依赖自带：memory_lane（桥原语）、
run_request（scope 白名单）、plan（邮件随附 instructions 的清单校验）。
"""

from __future__ import annotations

import file_lock
import os

# 与 run_request.RUNS_ROOT 同读 CEREBELLUM_RUNS_ROOT env（vla_registry._PLATFORM_DIR
# 同款「两侧 import 时求值、运行期无人重绑」约定）；桥文件与 run 目录同根、随
# 数据卷持久，目录 0o755 由首个写入方创建。
from data_sources.data_root import data_path  # noqa: E402  数据根统一解析（缺省不再钉 /data）
RUNS_ROOT = os.environ.get(
    "CEREBELLUM_RUNS_ROOT", data_path("cerebellum_runs")
)
# scope = L2/L3 长程任务 id：平台侧 <RUNS_ROOT>/long_memory/<scope>.txt
# （正文全量）+ <scope>.meta.json + <scope>.lock。护航测试把本常量重绑到临时
# 目录来隔离落盘（重绑定补丁须打在本模块上，见 tests/test_long_memory_bridge.py）。
LONG_MEMORY_ROOT = os.path.join(RUNS_ROOT, "long_memory")
# 单封 long_memory_update 邮件正文的长度上限（去首尾空白后 1..16384 字符）。
MEMORY_LONG_TEXT_MAX = 16384

# flock+原子读写原语与 K3 记忆 lane 共用（见模块头注释）。
from memory_lane import bridge_read as _long_bridge_read  # noqa: E402
from memory_lane import bridge_write as _long_bridge_write  # noqa: E402
# scope 白名单（字母数字开头 + . _ -，长度 ≤64）：与 /run、/memory 端点共用
# run_request 的同一份校验器，杜绝以目录穿越形态指定任意读写路径。
from run_request import _valid_memory_scope  # noqa: E402
# 邮件随附 instructions 的指令清单校验（§4.2）：与 /run 同一份规则。
import plan as instruction_plan  # noqa: E402
from mail import MAIL_PROTOCOL, MAIL_PROTOCOL_VERSION  # noqa: E402


def _memory_long_paths(scope):
    """scope -> (正文, meta, lock) 三个桥文件路径（文件名约定唯一归属本模块）。"""
    base = os.path.join(LONG_MEMORY_ROOT, scope)
    return base + ".txt", base + ".meta.json", base + ".lock"


def _memory_long_touch(scope):
    """/run 拉起前确保桥文件存在（不动已有内容/版本）——判定进程读空文件即可
    回占位文案；目录缺失时一并创建（首写方语义，0o755）。"""
    os.makedirs(LONG_MEMORY_ROOT, mode=0o755, exist_ok=True)
    txt_path, _, lock_path = _memory_long_paths(scope)
    with open(lock_path, "a", encoding="utf-8") as handle:
        file_lock.flock(handle, file_lock.LOCK_EX)
        try:
            if not os.path.exists(txt_path):
                with open(txt_path, "w", encoding="utf-8"):
                    pass
        finally:
            file_lock.flock(handle, file_lock.LOCK_UN)


def _memory_long_snapshot(scope):
    """副本读取视图：大脑尚未发过更新时 text=""、seq=0。"""
    txt_path, meta_path, lock_path = _memory_long_paths(scope)
    text, meta = _long_bridge_read(txt_path, meta_path, lock_path)
    try:
        seq = int(meta.get("seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    return {"scope": scope, "text": text, "seq": seq,
            "updated_by": meta.get("updated_by"), "updated_at": meta.get("updated_at")}


def _memory_long_write(scope, text):
    """邮件收件端唯一写入口：seq 续递增，所有权固定为 brain。"""
    os.makedirs(LONG_MEMORY_ROOT, mode=0o755, exist_ok=True)
    txt_path, meta_path, lock_path = _memory_long_paths(scope)
    _, meta = _long_bridge_write(txt_path, meta_path, text, "brain", lock_path)
    return meta


def _memory_long_mail_validate(req):
    """Validate one brain -> cerebellum long_memory_update envelope without applying.

    Returns ``(error_body, status)`` on rejection, ``None`` when the envelope is
    fully valid. Split from :func:`_memory_long_mail` so the /mail route can
    durably file a validated envelope into the receiving mailbox *before* the
    memory write (receive-first discipline); the 400 paths and their bodies are
    byte-identical to the combined form.
    """
    if not isinstance(req, dict) or req.get("event") != "long_memory_update":
        return {"error": "unsupported mail event"}, 400
    # Protocol metadata is additive for old senders, but a sender that opts in
    # must speak the version this receiver understands.  Failing closed here
    # prevents a future envelope from being partially applied as memory text.
    protocol = req.get("protocol")
    if protocol is not None and protocol != MAIL_PROTOCOL:
        return {"error": f"unsupported mail protocol: {protocol!r}"}, 400
    version = req.get("protocol_version")
    if version is not None and (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version != MAIL_PROTOCOL_VERSION
    ):
        return {"error": f"unsupported mail protocol_version: {version!r}"}, 400
    for field in ("message_id", "from", "to"):
        if not isinstance(req.get(field), str) or not req[field].strip():
            return {"error": f"mail {field} required"}, 400
    scope = str(req.get("memory_scope") or "").strip()
    if not _valid_memory_scope(scope):
        return {"error": "memory_scope 不合法（只允许字母数字开头 + . _ -，长度 ≤64）"}, 400
    text = req.get("text")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= MEMORY_LONG_TEXT_MAX:
        return {"error": f"text 需为非空字符串，去首尾空白后 1..{MEMORY_LONG_TEXT_MAX} 字符"}, 400
    instructions = req.get("instructions")
    if instructions is not None:
        try:
            instruction_plan.validate_instructions(instructions)
        except ValueError as exc:
            return {"error": str(exc)}, 400
    return None


def _memory_long_mail_apply(req):
    """Apply one already-validated long_memory_update envelope (200 body, code)."""
    scope = str(req.get("memory_scope") or "").strip()
    text = req["text"]
    instructions = req.get("instructions")
    if instructions is not None:
        instructions = instruction_plan.validate_instructions(instructions)
    meta = _memory_long_write(scope, text.strip())
    return {
        "ok": True,
        "message_id": req["message_id"],
        "protocol": MAIL_PROTOCOL,
        "protocol_version": MAIL_PROTOCOL_VERSION,
        "memory_scope": scope,
        "scope": scope,
        "seq": meta["seq"],
        "updated_by": "brain",
        "updated_at": meta["updated_at"],
        **({"task": req["task"]} if isinstance(req.get("task"), str) else {}),
        **({"instructions": instructions} if instructions is not None else {}),
    }, 200


def _memory_long_mail(req):
    """Validate and apply one brain -> cerebellum long_memory_update envelope."""
    rejected = _memory_long_mail_validate(req)
    if rejected is not None:
        return rejected
    return _memory_long_mail_apply(req)
