#!/usr/bin/env python3
'''watcher 共享内核：结构化日志、JSON 抽取、Monitor 信箱证据投影。

从 watcher.py（2026-09 拆分）平移：符号、语义、日志相位名零变化。判定头/纠错车道/记忆投影原先各自持有的私有工具统一收在这里，避免每个车道各写一份。本模块无状态、不 import grpc/PIL（画面标注的 PIL 是函数内延迟导入）。
'''

import json
import math
import os
import re
import time
from pathlib import Path

# 外部协作者统一在本模块绑定一次：判定/纠偏/采集/归位各车道只经 core.<名字>
# 调用，于是「一处绑定、一个 patch 点、全部调用点」（= 拆分前单文件同名语义）。
# 包门 watcher/__init__.py 的同名再导出 + __getattr__ 让 mock.patch.object(watcher,
# "k3_call") 直接改写这里的绑定。
from human_assist import read_assist as _read_human_assist
# MemoryLane / _motion 也是拆分前 watcher.py 的模块级绑定（2026-09-10 部署实测：
# Watcher.__init__ 的 core.MemoryLane、归位探头的 core._motion() 因缺绑定直接
# AttributeError，判定子进程起不来）。按同一纪律在这里绑一次。
from memory_lane import (MemoryLane, _fetch_robot_state, _motion, grab_snapshot,
                         img, k3_call)
from vla_status import VlaStatus
import home_judge
import motion_client
import motion_judge
import plan as instruction_plan
try:  # run-local VLA/Watcher hot-configuration channel
    import runtime_overrides
except Exception:  # pragma: no cover - standalone/minimal images may omit it
    runtime_overrides = None  # type: ignore[assignment]

# Judge state vocabulary (contract §4.2): the three run-terminal/motion states plus
# MISTAKE — 目标仍可达、但正在做错的事（抓错对象/放错容器）。mistake 占滑窗位、
# 有独立确认阈值（mistake_confirm_n），确认后触发可选纠错，绝不直接进入终局路径。
JUDGE_STATES = ("complete", "ongoing", "error", "mistake")
DEFAULT_STATE_ACTIONS = {
    "ongoing": ["silent"],
    "complete": ["advance", "end", "stop", "mail"],
    "error": ["end", "stop", "mail"],
    "mistake": ["correction"],
}
MAX_JUDGE_CONCURRENCY = 8

# 规则判定头（watcher_scheme=rules，2026-09 用户定调）：本进程复用同一判定
# 管道但不调任何模型——每判定轮合成一票 ongoing（帧指纹照常绑定），启用规则
# （当前 = 归位判断 home_judge）的触发采样在收集侧把该轮替换为 complete
# （与 Link 的「规则兜底」同一通道：滑窗 confirm_n/子步推进/终局桥/接管抑制
# 全部照走）。VLM 三件套不需要、记忆车道已整链退役（2026-10 解耦：观察归
# Monitor；main() 的 VLM 必填门对本模式豁免）。
def log(event: dict) -> None:
    # 判定者标签（live/回放详情都能一眼看出「这条是谁判的」）：本进程产出
    # 默认 model；人工辅助事件自带 judge=human_assist，setdefault 不覆盖。
    event.setdefault("judge", "model")
    # 统一系统事件流要跨文件排序（watcher/vla/monitor 三份日志共用一条时间轴），
    # 所以每行都打墙钟 ts（epoch 秒）；旧 run 无 ts 的行由归并器按文件内顺序排。
    event.setdefault("ts", round(time.time(), 3))
    print(json.dumps(event, ensure_ascii=False), flush=True)


def _judge_concurrency(value=None):
    """Resolve Judge workers into the inference service's supported [1, 8] range."""
    raw = os.environ.get("VLM_WATCHER_JUDGE_CONCURRENCY", "8") if value is None else value
    try:
        parsed = int(raw)
    except (ValueError, TypeError):
        parsed = MAX_JUDGE_CONCURRENCY
    return min(max(parsed, 1), MAX_JUDGE_CONCURRENCY)


def _env_float(name, default):
    """Env float parsed SAFELY: unset/empty/unparsable/non-finite/≤0 = unset → default.
    The compose ${VAR:-} idiom exports set-but-EMPTY values and float('') would die with
    a raw ValueError at parser-build time, before any structured logging."""
    try:
        v = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return v if math.isfinite(v) and v > 0 else default
# ----------------------------- K3 + camera I/O ------------------------------
def parse_json(text):
    m = re.search(r"\{.*\}", text, re.DOTALL)
    return json.loads(m.group(0)) if m else {}
# ------------------------- Monitor 自留信箱（2026-09 监视方案） -------------------------
# Monitor 方案把中期记忆解耦为独立监视进程：产出走邮件，watcher 是被抄送方，
# 判定上下文按「自留信箱里最新的邮件」管理（--monitor-inbox）。信箱文件就是
# Mailer 抄送自留的那一份原件——格式即 xr-mail 信封，读口容忍缺失/坏行。
_MONITOR_INBOX_READ_CAP = 256 * 1024


def _monitor_inbox_mids(path, limit):
    """读 Monitor 自留信箱最近 limit 封中期邮件的判定证据。

    证据文本 = 信里的 ledger 原文（机器台账，judge 照旧过
    _direct_memory_evidence 投影），缺 ledger 时叙事 summary 兜底。
    只认 event=progress/tier=mid 的汇报邮件；文件不在、行坏、形状不符
    一律跳过——判定永远不能因为信箱空隙被判死。"""
    if not path or limit <= 0:
        return []
    try:
        data = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if len(data) > _MONITOR_INBOX_READ_CAP:
        data = data[-_MONITOR_INBOX_READ_CAP:]
    rows = []
    for line in data.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            mail = json.loads(line)
        except ValueError:
            continue
        if not isinstance(mail, dict):
            continue
        if mail.get("event") != "progress" or mail.get("tier") != "mid":
            continue
        text = (str(mail.get("ledger") or "").strip()
                or str(mail.get("summary") or "").strip())
        if text:
            rows.append(text)
    return rows[-limit:]


def _observation_seconds(value):
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise TypeError("missing physical observation timestamp")
    return float(value)


def _monitor_records(path, *, task_id, before, target_step=None,
                     correction_episode=None):
    """Read bounded monitor mail for one target epoch.

    ``before`` is the frontier physically observed by this judge.  Rows must
    identify their run and observation interval; unknown metadata never gets
    guessed into this target. Missing rows remain an observation gap, not an
    exception that should turn a live watcher into a stop.
    """
    if not task_id:
        raise ValueError("scoped Monitor evidence requires task_id")
    frontier = _observation_seconds(before)
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - _MONITOR_INBOX_READ_CAP))
            data = handle.read(_MONITOR_INBOX_READ_CAP).decode("utf-8", errors="replace")
        if size > _MONITOR_INBOX_READ_CAP:
            data = data.split("\n", 1)[-1]
        rows = []
        seen = set()
        for line in data.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(row, dict) or (row.get("event"), row.get("tier")) != ("progress", "mid"):
                continue
            if (row.get("in_reply_to") or row.get("task_id")) != task_id:
                continue
            if target_step is not None and row.get("step_id") not in (None, target_step):
                continue
            if correction_episode is not None:
                if row.get("correction_episode") != correction_episode:
                    continue
            elif row.get("correction_episode") is not None:
                continue
            try:
                observed_at = _observation_seconds(row.get("observed_at"))
                observed_from = _observation_seconds(row.get("observed_from"))
            except (ValueError, TypeError):
                log({"phase": "monitor_mail_skip", "reason": "invalid_observation_metadata",
                          "task_id": task_id, "message_id": row.get("message_id")})
                continue
            if observed_at > frontier or observed_from > frontier:
                continue
            if isinstance(row.get("goal_id"), str) and row.get("goal_id"):
                # goal identity is optional while a Plan is not attached, but
                # if it matches another active goal the caller can filter it.
                pass
            seq = row.get("mid_seq")
            if seq is not None:
                if seq in seen:
                    continue
                seen.add(seq)
            text = str(row.get("summary") or "").strip()
            legacy = str(row.get("ledger") or "").strip()
            if not text and not legacy:
                continue
            rows.append({
                "kind": "narrative_and_structured_observation",
                "narrative": text or None,
                "has_narrative": bool(text),
                "task_id": task_id,
                "step_id": row.get("step_id", target_step),
                "goal_id": row.get("goal_id"),
                "correction_episode": row.get("correction_episode", correction_episode),
                "observed_from": observed_from,
                "observed_at": observed_at,
                "mid_seq": seq,
                "window_id": row.get("window_id"),
                "revision": row.get("revision"),
                "message_id": row.get("message_id"),
                "text": text or legacy,
                "structured": legacy or text,
            })
        return rows[-30:]
    except OSError:
        return []


def _monitor_inbox_long(path):
    """读 Monitor 自留信箱最新一封长期（tier=long）邮件的叙述文本。

    内置长期（2026-10 重设计）= Monitor 进程定期压缩自己的叙述产出：
    tier=long 的 progress 邮件（MEMORY 输出，events 形 JSON，judge 照旧过
    _direct_memory_evidence 投影）。只取最新一封——长期是「全程压缩摘要」，
    新版覆盖旧版。文件不在、行坏、形状不符一律空串——判定不能因为信箱
    空隙被判死（未到首个压缩周期 = 尚无长期记忆，与没开一样）。"""
    if not path:
        return ""
    try:
        data = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(data) > _MONITOR_INBOX_READ_CAP:
        data = data[-_MONITOR_INBOX_READ_CAP:]
    latest = ""
    for line in data.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            mail = json.loads(line)
        except ValueError:
            continue
        if not isinstance(mail, dict):
            continue
        if mail.get("event") != "progress" or mail.get("tier") != "long":
            continue
        text = str(mail.get("summary") or "").strip()
        if text:
            latest = text
    return latest


def _direct_memory_evidence(text):
    """Project a structured memory summary onto decision-grade events only.

    Raw summaries remain available in logs/UI, but the judge must not be anchored
    by prose such as "possibly still on the table". Memory prompts emit JSON with
    per-event evidence; only direct events cross into the decision prompt. This is
    schema parsing, not case/language-specific reason parsing.
    """
    try:
        parsed = parse_json(text)
    except Exception:
        parsed = {}
    events = parsed.get("events") if isinstance(parsed, dict) else None
    if not isinstance(events, list) and isinstance(parsed, dict):
        transitions = parsed.get("transitions")
        if isinstance(transitions, list):
            events = []
            for item in transitions:
                if not isinstance(item, list) or len(item) < 6 or item[2] == "none":
                    continue
                events.append({
                    "frame": item[0], "time": item[1], "type": item[2],
                    "object": item[3], "destination": item[4], "evidence": item[5],
                })
    if not isinstance(events, list):
        return "(no structured direct events)"
    direct = []
    for event in events:
        if (not isinstance(event, dict) or event.get("evidence") != "direct"
                or event.get("type") not in {"grasp", "carry", "place", "drop"}):
            continue
        cleaned = {key: event.get(key) for key in
                   ("frame", "time", "type", "object", "destination", "evidence")
                   if key in event}
        # A fixed transition ledger may contain the same object in carry state for
        # several adjacent frames. Keep the newest consecutive carry instead of
        # flooding the Judge prompt; the complete slot ledger remains in logs/UI.
        if (direct and cleaned.get("type") == "carry"
                and direct[-1].get("type") == "carry"
                and direct[-1].get("object") == cleaned.get("object")):
            direct[-1] = cleaned
        elif not direct or cleaned != direct[-1]:
            direct.append(cleaned)
    return json.dumps({"direct_events": direct}, ensure_ascii=False,
                      separators=(",", ":"))


# 画面标注 _labeled_img 的单源在 prompting.py（拆分时的家；
# tests/test_watcher_callsites.py 的 AST 护栏按那边的 FunctionDef 验调用点
# 签名）。本模块只在尾部再导出，保住拆分前公开名 core._labeled_img
# （包门 __init__ 的 from .core import 与历史调用面不变）。
# 故意放模块尾：prompting 回头 from .core import img, log——此刻本模块已
# 定义完毕，core → prompting → core 的环按「core 恒定先入」确定化消解
# （包内一切入口都经包门 __init__ 先进本模块）。
from .prompting import _labeled_img  # noqa: E402,F401
