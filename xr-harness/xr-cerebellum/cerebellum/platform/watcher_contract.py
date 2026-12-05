#!/usr/bin/env python3
"""Watcher 契约收尾的共享实现（docs/reference/WATCHER_CONTRACT.md §1/§4）——所有判定头
（watcher.py 的 Link VLM / human_watcher.py 人工判定）
以及 server 的兜底终局邮件共用的唯一一份「契约收尾样板」。

每个判定头到达终局都要做同样三件事，本模块逐一承载：

  1. 物理收尾归因（attribute_stopped_by，最特异优先）：
     判定成立且停机权开 → stopper（watcher/human）；哨兵带原因 → terminate
     （外部 /terminate）；VLA 快照显示循环先死（exit JSON rc 异常，或日志尾有
     Traceback）→ vla_exit（控制链路先死）；否则 → budget（cycle 预算跑满）。
  2. 唯一一封终局 task_result 邮件（send_task_result）：envelope 骨架
     （in_reply_to/from/to/subject/event/verdict/success/report/reason/elapsed_s/
     stopped_by + 元数据字段）由 build_task_result_envelope 统一组装；各头独有
     字段（steps 台账 / vla 快照 / run_mode）经 extra 字典合入——
     文案与专有字段不强求统一。
  3. exactly-once 收尾（全契约最敏感的不变量，§1 明文）：**先发邮件，送达成功
     （Mailer status == "sent"）之后才写 --result-marker**——marker 不存在时
     server 会发兜底 task_result，所以这个顺序绝不可交换；发送失败绝不写
     marker，把兜底邮件留给 server，保证大脑恰好听到一次终局。

judge 的判据不再是一份可安装的数据（2026-09 取消 watcher_tasks 预设层）：
Link 只有内置的一套判据（watcher/link_task.py），所以原先在此的
validate_judge_task / install_judge_task / WATCHER_TASKS_DIR 一并退场。

本模块无 grpc/VLM 依赖（与 watcher_registry.py 同级，仅依赖标准库），任何判定头
与 server 都可直接 import。env_flag/env_int 是各 watcher 进程 argparse 构建期的
共享解析助手（原先在五个文件里各有一份逐字副本）。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path


__all__ = [
    "env_flag", "env_int", "stop_sentinel_reason", "STOP_LABELS", "shadow_reason",
    "attribute_stopped_by", "build_task_result_envelope", "send_task_result",
    "watcher_judge_id",
]


def env_flag(name, default=None):
    """把 env 变量解析成 bool；未设置/未知值回落 default。

    （原 watcher.py / human_watcher.py / memory_lane.py /
    server.py 各一份逐字副本，收敛于此。）各判定 lane 的 thinking 开关用
    default=None 表达「继承主开关」。"""
    v = os.environ.get(name, "").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return default


def env_int(name, default):
    """env 整数安全解析：未设置/空/不可解析 = default。

    compose 的 ${VAR:-} 惯用法会导出「设了但为空」的变量，裸 int('') 会在
    argparse 构建期抛异常（早于任何结构化日志），必须在此吞掉。"""
    try:
        return int(os.environ.get(name, ""))
    except (ValueError, TypeError):
        return default


def stop_sentinel_reason(stop_file) -> str:
    """stop 哨兵文本的首行（截 200 字）：/terminate 把终止原因写进哨兵；判定头
    自己的 enforced 停止只是空 touch；预算耗尽根本不产生哨兵。哨兵不存在/
    不可读/纯空白一律返回 ""——收尾路径绝不能因为读哨兵而崩。"""
    try:
        text = Path(stop_file).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    # Runtime authority writes a structured sentinel. Legacy readers treated it
    # as a plain-text /terminate reason, reducing pretty JSON to its first ``{``
    # and misattributing an internal VLA exit as an operator termination.
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        reason = str(payload.get("reason") or "").strip()
        # These coordinator events merely wake the watcher after the motion loop
        # has already ended. Let attribute_stopped_by inspect exit.json instead.
        if payload.get("by") == "runtime_authority" and reason.startswith(
                ("legacy_run_exit", "legacy_run_error")):
            return ""
        return reason.splitlines()[0][:200] if reason else ""
    return text.splitlines()[0][:200]


# 影子模式（停机权关）下的物理停止标签——watcher.py 与 human_watcher.py 原各持
# 一份逐字相同的映射，统一在此作为「仅判定未停机」reason 后缀的取词来源。
STOP_LABELS = {"terminate": "手动终止", "vla_exit": "VLA 循环先行退出", "budget": "cycle 预算跑满"}


def shadow_reason(reason, stopped_by):
    """影子模式 reason 后缀：判定照常进邮件，但物理收尾归因他方
    （停机权关——判定成立也不落哨兵，任务跑到预算/手动终止才结束）。"""
    return f"{reason}（watcher 仅判定未停机 — {STOP_LABELS.get(stopped_by, stopped_by)}）"


def attribute_stopped_by(*, judged, enforced, cancel_reason="", vla=None, stopper="watcher"):
    """终局物理停止归因级联（最特异优先，契约 §1）：

      judged 且 enforced → stopper（各头传自己的名：watcher / human）
      哨兵带原因         → terminate（外部 /terminate）
      VLA 先死           → vla_exit（exit JSON rc 异常，或日志尾 Traceback——
                           run 死在 VLA/控制链路上，不是任务没做完）
      其余               → budget（cycle 预算跑满）

    vla 为 vla_status.VlaStatus.snapshot() 返回的 dict；传 None/空 dict 时后两级
    退化为 budget（无 VLA 感知的判定头同样可用前两级归因）。"""
    if judged and enforced:
        return stopper
    if cancel_reason:
        return "terminate"
    if (vla or {}).get("exited") and ((vla or {}).get("rc") or (vla or {}).get("error_tail")):
        return "vla_exit"
    return "budget"


def build_task_result_envelope(*, task_id, instance_id, brain_id, instruction, verdict,
                               reason, report, started_at, stopped_by,
                               watcher_type="", watcher_scheme="", group_id="",
                               card_id="", operator_id="", extra=None):
    """组装 task_result 终局邮件 envelope（契约 §4 必备字段 + 元数据字段）。

    三个消费方（两个判定头 + server 兜底邮件）共用同一骨架；各头专有字段
    （steps 台账 / vla 快照 / run_mode）走 extra 字典在此合入。
    watcher_type 留空 = 整个键不写（server 兜底邮件没有判定头，保持旧 wire
    形状）；watcher_scheme 空值同样省略，group_id 空值规范为 None（无归属）。
    card_id / operator_id 是数采溯源对（任务卡片 × 执行人）——空值整个键省略
    （旧 wire additive：大脑侧不认识的消费方照旧忽略，不认识的键不读）。"""
    envelope = {
        "in_reply_to": task_id,               # 请求邮件的 message_id（回复串线）
        "from": f"cerebellum:{instance_id}",  # 发件人：cerebellum:<实例 id>
        "to": brain_id,
        "subject": f"Re: task: {instruction[:60]}",
        "event": "task_result",
        "task_id": task_id,
        "instruction": instruction,
        "verdict": verdict,                   # complete | error | incomplete
        "success": verdict == "complete",
        "report": report,
        "reason": reason,
        "elapsed_s": round(time.time() - started_at, 1),
        "stopped_by": stopped_by,
    }
    if watcher_type:
        envelope["watcher_type"] = watcher_type
    if watcher_scheme:
        envelope["watcher_scheme"] = watcher_scheme
    envelope["group_id"] = group_id or None   # 无长程任务组归属为 null
    if card_id:
        envelope["card_id"] = card_id         # 数采卡片归因（无卡 run 省略）
    if operator_id:
        envelope["operator_id"] = operator_id # 执行人归因（未填 operator 省略）
    if extra:
        envelope.update(extra)
    return envelope


def send_task_result(mailer, log, *, task_id, instance_id, brain_id, instruction,
                     verdict, reason, report, started_at, stopped_by,
                     watcher_type="", watcher_scheme="", group_id="",
                     card_id="", operator_id="", result_marker="", extra=None):
    """契约收尾统一入口：发邮件 → 记 watcher_mail 事件 → 送达成功才写 marker。

    不变量（契约 §1）：**先发邮件、成功后才写 result-marker，顺序绝不可交换**——
    marker 是 server 兜底邮件的抑制开关；未送达就写 marker = 大脑收到两封终局。
    发送失败只降级为 status 字段、写 marker 失败只吞掉，收尾路径绝不抛异常。
    返回 Mailer.send 的结果 {'status', 'mail'}。"""
    envelope = build_task_result_envelope(
        task_id=task_id, instance_id=instance_id, brain_id=brain_id,
        instruction=instruction, verdict=verdict, reason=reason, report=report,
        started_at=started_at, stopped_by=stopped_by, watcher_type=watcher_type,
        watcher_scheme=watcher_scheme, group_id=group_id, card_id=card_id,
        operator_id=operator_id, extra=extra)
    mailed = mailer.send(envelope)
    log({"phase": "watcher_mail", "verdict": verdict, "success": verdict == "complete",
         "status": mailed["status"]})
    # exactly-once（见 docstring）：仅当邮件真正送达（POST status == 'sent'）才写
    # marker；spooled/send_failed 都不写——把兜底终局邮件留给 server。
    if result_marker and mailed.get("status") == "sent":
        try:
            Path(result_marker).write_text(
                json.dumps({"verdict": verdict, "success": verdict == "complete"}),
                encoding="utf-8")
        except OSError:
            pass
    return mailed


def watcher_judge_id(task_id, seq, family="link"):
    """Return a stable, human-locatable id for one watcher judgment.

    ``seq`` is unique within a run; namespacing it with the run/task id makes
    the identifier safe to use across recordings, agents and watcher heads.
    """
    raw = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(task_id or "run")).strip("-") or "run"
    try:
        number = int(seq)
    except (TypeError, ValueError):
        number = 0
    label = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(family or "link")).strip("-") or "link"
    return f"{raw}:{label}-watcher:{number:04d}"
