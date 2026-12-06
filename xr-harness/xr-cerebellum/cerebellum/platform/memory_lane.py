#!/usr/bin/env python3
"""Shared mid/long-term memory lane (docs/reference/WATCHER_CONTRACT.md §分层模型).

The watcher architecture is lane-based: every run has exactly one JUDGE lane
(主判定层) and optional memory lanes. This module is the platform's shared K3
implementation of the mid/long-term memory lanes, used two ways:

  1. IN-PROCESS  — watcher.py (the Link scheme) instantiates MemoryLane and
     feeds it frames from its own capture buffer; behavior is byte-identical
     to the historical built-in summarizer.
  2. STANDALONE  — `python3 memory_lane.py ...` attaches mid/long lanes to a
     judge that has none (human — registry lanes "attachable"). It captures
     its own 1 fps front frames from motion GetObs.
  3. MONITOR     — 2026-09 监视方案（与判定方式正交的独立进程）：中期观察
     解耦为独立监视通道，产出只走邮件——阶段汇报低等级发大脑、抄送自己
     进 --cc-self-inbox 自留信箱（watcher 判定上下文按最新邮件读）；监视
     规则命中另发 monitor_alert 重要邮件。server 以本形式拉起。

Lane rules (contract):
  - NEVER writes the stop sentinel, NEVER sends task_result, NEVER touches the
    result-marker — terminal judgement is the judge lane's alone.
  - Emits mid_summary / *_error events on stdout JSONL. A legacy standalone
    lane without a brain replica may still emit local long_summary events.
  - Mails informational `progress/tier=mid` narratives to the brain. In platform
    bridge mode, long-term memory is brain-owned and this lane is read-only.
  - Watches the run's stop/pause sentinels: stop-file -> exit; pause shifts
    the cadence like the built-in lane (paused ticks don't count).
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import file_lock
import io
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import brain_vision
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import motion_client  # noqa: E402  共享常驻 motion gRPC channel(内部延迟加载 grpc/proto, 无 grpc 环境可安全 import)
from mail import Mailer  # noqa: E402  cerebellum->brain mail protocol
# env 解析助手与各判定头共享一份（原先在各 watcher 进程里逐字重复）。
from watcher_contract import env_flag as _env_flag  # noqa: E402
# 观察画面布局 / 曝光门 / 负载预算 / 监视核对调用（监视通道专用）。
# 纯函数：快照进、JPEG/文本出；监视进程不依赖本模块，只有它依赖本模块。
import monitor_checks
import monitor_frames
from output_language import DEFAULT_OUTPUT_LOCALE, OUTPUT_LANGUAGES, fixed_output_locale, output_language_instruction

# 通道层的**规范帧**契约（M2 2026-09-17）：三路相机在四条链里各写一遍字段抽取，
# 正是"加一路相机要改四处"的根源。这里接入同一套字段名。缺 bindings 时降级为
# 等价就地实现（`_canonical_frames_from_obs` 里说明），不静默换形状。
_CEREBELLUM_ROOT = str(Path(__file__).resolve().parent.parent)
if _CEREBELLUM_ROOT not in sys.path:
    sys.path.insert(0, _CEREBELLUM_ROOT)
try:
    from bindings import frame_source as _frame_source  # noqa: E402
except Exception:  # noqa: BLE001 - watcher 要能在没有 bindings 的环境里起
    _frame_source = None


def log(event: dict) -> None:
    # 统一系统事件流（GET /events）要跨文件排序：监视进程的每行也打墙钟 ts（epoch 秒）。
    event.setdefault("ts", round(time.time(), 3))
    print(json.dumps(event, ensure_ascii=False), flush=True)


def completion_url(base_url):
    """Return exactly one OpenAI-compatible chat-completions endpoint.

    Platform configuration surfaces accept both the conventional API base
    (``.../v1``) and the complete endpoint copied from a gateway's curl
    example (``.../v1/chat/completions``).  The lane callers historically
    appended the route unconditionally, which made the latter form turn into
    ``.../chat/completions/chat/completions``.  Keep the value the operator
    entered intact in configuration and normalize only at the wire boundary.
    """
    value = str(base_url or "").strip().rstrip("/")
    suffix = "/chat/completions"
    if value.lower().endswith(suffix):
        return value
    return value + suffix


def k3_call(base_url, model, key, content, budget=2048, thinking=True, timeout=120,
            json_object=False, usage_out=None):
    """One chat completion. Returns (text, infer_s, finish_reason) — finish_reason is
    reported even with thinking hard-off because a cut-off still ends at
    finish="length", and callers/logs should be able to tell.

    Thinking off: two spellings are sent together. The Moonshot-platform form
    {"thinking": {"type": "disabled"}} is accepted-but-IGNORED by SGLang stacks
    (reasoning still runs, reasoning_tokens > 0 — measured on the sz-infer kimi-k3
    deployment, /models says owned_by=sglang). The switch that actually works there
    is chat_template_kwargs {"thinking": False}: reasoning_content empty,
    reasoning_tokens=0, judge latency drops ~3-8s -> ~0.7s (measured). Both forms
    together are valid on both stacks; each ignores the form it doesn't know.

    With reasoning genuinely off the model occasionally wraps the JSON answer in a
    markdown ```json fence — parse_json tolerates that (it extracts the first
    {...} block; raw json.loads of the text would not).

    kimi-k3 occasionally goes into a reasoning spiral when thinking IS enabled.
    A finish="length" call with no visible text is worthless to every
    caller (judge parses it as an error, summaries store an empty memory entry), so
    that case gets one transparent retry before giving up.

    The client deliberately omits max_tokens for every lane. The model service owns
    its output stopping policy; thinking budget_tokens only bounds explicit reasoning."""
    body = {
        "model": model,
        "thinking": ({"type": "enabled", "budget_tokens": budget} if thinking else {"type": "disabled"}),
        "messages": [{"role": "user", "content": content}],
    }
    if json_object:
        # SGLang's JSON mode prevents occasional Kimi tool-call token leakage
        # (the semantic fields exist, but are otherwise not valid JSON). This is
        # an output-format constraint, not a second inference or extra reasoning.
        body["response_format"] = {"type": "json_object"}
    if not thinking:
        # The switch SGLang actually honors (the Moonshot "disabled" form above is
        # ignored there); harmless on Kimi-platform stacks. See the docstring.
        body["chat_template_kwargs"] = {"thinking": False}
    url = completion_url(base_url)
    t0 = time.time()
    text, finish = "", ""
    for attempt in (1, 2):
        if base_url == brain_vision.BRAIN_VISION_URL:
            resp = brain_vision.request(body, timeout=timeout)
        elif base_url == brain_vision.BRAIN_TEXT_URL:
            try:
                resp = brain_vision.request(body, timeout=timeout, text_only=True)
            except (OSError, ValueError) as exc:
                raise RuntimeError("XR Brain 默认模型暂不可用，请在「设置 → 模型」检查默认模型及连接。") from exc
        else:
            req = urllib.request.Request(
                url, data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                resp = json.load(response)
        if usage_out is not None:
            usage = resp.get("usage")
            if isinstance(usage, dict):
                # Sum provider-reported usage across retry attempts. Missing
                # counts stay absent, including unsupported reasoning usage.
                counts = {key: usage.get(key) for key in ("prompt_tokens", "completion_tokens")}
                details = usage.get("completion_tokens_details")
                if isinstance(details, dict):
                    counts["reasoning_tokens"] = details.get("reasoning_tokens")
                for field, count in counts.items():
                    if type(count) is int and count >= 0:
                        usage_out[field] = usage_out.get(field, 0) + count
            usage_out["attempts"] = attempt
        choice = resp["choices"][0]
        text = (choice["message"].get("content") or "").strip()
        finish = choice.get("finish_reason") or ""
        if text or finish != "length":
            break  # got content, or a real cutoff with partial text to keep
    return text, round(time.time() - t0, 2), finish


# ------------------- 摘要调用的失败语义（不受最大并行数影响） -------------------
# 记忆 lane 在独立线程里直连推理网关，从不占用 judge 并发槽（watcher 的
# ThreadPoolExecutor）。「最大并行数」对它唯一的间接耦合是共享网关排队：
# judge 并发打满时，mid/long 摘要请求排在批次后面是常态（生产实测 judge
# infer 尾部 ~13s，再叠排队税轻松越过 15s）。旧实现把单次墙钟夹在 15s，
# 排队越过即记 mid/long_summary_error——WebUI 的「摘要生成失败: URLError:
# <urlopen error timed out>」。mid/long 记忆是 mistake 检出率的支柱
# （kimi-k3 Watcher 延迟分析 260824 §5.3），不能被并发饿死：单次墙钟预算
# 放宽到 60s，排队超时/连接瞬断/网关 5xx 就地重试；三次皆败才回到既有
# 「本段失败 + 下一段带更宽历史修复」路径。
_SUMMARY_TIMEOUT_S = 60
_SUMMARY_ATTEMPTS = 3
_SUMMARY_RETRY_BACKOFF_S = 2.0


def _summary_retryable(exc):
    """网关挤兑/瞬断类错误值得就地重试；请求自身的 4xx 立刻失败，重试无益。
    HTTPError 是 URLError 的子类，两档判定顺序不能反。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))


def _motion():
    """Load hardware-independent observation messages."""
    from cerebellum_robot.motion_pb2 import GetObsRequest, GetStateRequest
    return GetObsRequest, GetStateRequest


def _canonical_frames_from_obs(obs):
    """motion `GetObs` 响应 → 规范帧（`{流名: 规范帧}`）。

    通道层 `bindings.frame_source` 定的帧字段是唯一一套：数据 / 格式 / 坐标系 /
    头戳 / 戳来源。本函数只做"proto 属性 → 规范字段名"的搬迁（proto 的形状知识
    本来就该在这一层），字段命名与缺省由 `normalize_frames()` 统一裁决。

    bindings 不可用时降级为等价的就地实现（**键集合与语义完全一致**），并在日志里
    留一句——不静默换形状。
    """
    raw = {}
    for field, stream in (("camera_front", "camera_front"),
                          ("camera_left", "camera_left"),
                          ("camera_right", "camera_right")):
        image = getattr(obs, field, None)
        raw[stream] = {
            "data": bytes(getattr(image, "data", b"") or b""),
            "format": str(getattr(image, "format", "") or ""),
            "frame_id": str(getattr(image, "frame_id", "") or ""),
            "timestamp_unix_ms": int(getattr(image, "timestamp_unix_ms", 0) or 0),
            "timestamp_source": str(getattr(image, "timestamp_source", "") or ""),
        }
    if _frame_source is None:
        return raw
    return _frame_source.normalize_frames(raw, name="motion.get_obs").frames


def grab_snapshot(address, timeout=5.0, with_state=False):
    """Capture images with paired telemetry in managed platform operation.

    Pairing failure is explicit: no independently fetched state may describe an
    older image. Standalone callers retain their legacy optional state behavior.
    """
    GetObsRequest, GetStateRequest = _motion()
    # rgb_only: no snapshot consumer needs the depth channel — the motion
    # server skips the vendor depth read (~1/4 of a round-trip on cache misses).
    # 走 motion_client 常驻 channel(2026-08 审计): 此前每帧 insecure_channel
    # 新建连接即弃, 1fps 采集热路径白付握手且客户端堆积 TIME_WAIT(故障形态见
    # motion_client 模块头);GetObs 是幂等读, retry_once=True 仅在连接级失败
    # (UNAVAILABLE)时重建通道再试一次, 其余异常照旧向上抛给调用方处理。
    from cerebellum_robot import platform_observations
    paired_state = None
    provenance = None
    if platform_observations.configured():
        from observations.snapshot import paired_observation
        obs, paired_state, provenance = paired_observation(
            address, motion_client.stub_raw(address), timeout, allow_image_only=True)
    else:
        obs = motion_client.call(
            "GetObs", GetObsRequest(rgb_only=True), timeout,
            retry_once=True, address=address)
    # F4 (replay-alignment-audit.md): 三路相机头戳(毫秒)+frame_id 加性透传。
    # 头戳是逐帧物理钟——watcher 判定帧与录制样本帧的精确绑定靠它(此前只留
    # 前摄秒级 ts,左右摄时间戳在 grab_snapshot 就被丢弃)。frame_id 是 ROS
    # 坐标系名(非逐帧唯一),仅作诊断。0 = 头戳缺失(旧后端),消费方按未知处理。
    # 时间对齐原则：每个 ts 的来源随行（header=帧产生时刻 / fallback=读取
    # 时刻顶替 / ""=旧 motion 未带字段）——顶替不再静默混进 t_frame 通道；
    # snap["ts"] 缺头戳时是本次 grab 的读取时刻，按 fallback 标记。
    #
    # M2 2026-09-17：帧字段的抽取走通道层的**规范帧**契约（bindings.frame_source），
    # 不再在这里手写 9 个键——同一种东西（三路的 数据/头戳/戳来源/坐标系）在四条
    # 链里各写一遍正是"加一路相机要改四处"的来源。输出字典的键**逐字保持不变**
    # （下游 watcher/录制/回放按它读）。
    frames = _canonical_frames_from_obs(obs)
    front_ms = int(frames["camera_front"]["timestamp_unix_ms"])
    ts = float(front_ms) / 1000.0 if front_ms > 0 else time.time()
    snapshot = {
        "ts": ts,
        "ts_source": str(frames["camera_front"].get("timestamp_source") or "unknown") if front_ms > 0 else "fallback",
    }
    for short, stream in (("front", "camera_front"), ("left", "camera_left"),
                          ("right", "camera_right")):
        frame = frames[stream]
        snapshot[short] = base64.b64encode(frame["data"]).decode()
        snapshot[f"{short}_ts_unix_ms"] = int(frame["timestamp_unix_ms"])
        snapshot[f"{short}_ts_source"] = str(frame["timestamp_source"])
        snapshot[f"{short}_frame_id"] = str(frame["frame_id"])
    if provenance is not None:
        snapshot.update(provenance)
        snapshot["robot_state_text"] = (_format_robot_state(paired_state) if paired_state is not None
            else "(paired robot state unavailable: " + provenance["state_error"] + ")")
    if (with_state or provenance is not None) and (provenance is None or paired_state is not None):
        # Telemetry failure must never cost a frame: the snapshot simply has no
        # "state" and the prompt degrades to the picture-only form.
        try:
            state = paired_state if provenance is not None else motion_client.call(
                "GetState", GetStateRequest(), timeout, retry_once=True, address=address)
            snapshot["state"] = {
                arm: {
                    "gripper": float(getattr(getattr(state, arm), "gripper", 0.0) or 0.0),
                    "end_pose": list(getattr(getattr(state, arm), "end_pose", []) or []),
                    "joints_vel": list(getattr(getattr(state, arm), "joints_vel", []) or []),
                }
                for arm in ("left", "right")
            }
            snapshot["state_ts_unix_ms"] = int(getattr(state, "timestamp_unix_ms", 0) or 0)
        except Exception:
            snapshot.pop("state", None)
    return snapshot


def _fetch_robot_state(address, timeout=3.0):
    """Fetch robot telemetry (GetState) and format as an annotated text block. Each field
    carries its meaning + range so the LLM can interpret it without guessing:
    - end_pose xyz in meters (workspace bounds annotated)
    - gripper 0=closed, 1.89=full open (<0.3 ≈ grasping an object)
    - joints 6×rad, wrench 6×N (force/torque at the wrist)
    Returns a short string; "(unavailable)" on error so prompts degrade gracefully."""
    _, GetStateRequest = _motion()
    try:
        # 常驻 channel + 连接级失败重试一次(理由同 grab_snapshot:GetState 是
        # 幂等读);失败仍落入下方 except, 降级为括号提示串让 prompt 优雅退化。
        resp = motion_client.call(
            "GetState", GetStateRequest(), timeout,
            retry_once=True, address=address)
    except Exception as exc:
        return f"(robot state unavailable: {type(exc).__name__})"

    return _format_robot_state(resp)


def _format_robot_state(resp):
    """Format already selected telemetry without performing another read."""
    def _arm(label, arm):
        ep = list(arm.end_pose)
        xyz = ep[:3] if len(ep) >= 3 else [0, 0, 0]
        quat = ep[3:7] if len(ep) >= 7 else [0, 0, 0, 1]
        g = float(arm.gripper)
        joints = list(arm.joints_pos) if arm.joints_pos else []
        wrench = list(arm.wrench_local) if arm.wrench_local else []
        return (
            f"  {label}:\n"
            f"    末端位置 xyz=({xyz[0]:.3f}, {xyz[1]:.3f}, {xyz[2]:.3f}) m "
            f"[工作空间: x∈-0.08~0.35, y∈-0.20~0.20, z∈-0.18~0.35]\n"
            f"    姿态四元数 (qx,qy,qz,qw)=({quat[0]:.3f},{quat[1]:.3f},{quat[2]:.3f},{quat[3]:.3f})\n"
            f"    夹爪开合={g:.3f} [0=闭合, 1.89=全开; <0.3≈已抓住物体]\n"
            f"    关节角(6×rad)=[{', '.join(f'{j:.2f}' for j in joints[:6])}]\n"
            f"    腕部力矩(6×N)=[{', '.join(f'{w:.1f}' for w in wrench[:6])}]"
        )
    lines = [_arm("左臂", resp.left), _arm("右臂", resp.right)]
    return "机器人遥测（含工作空间与夹爪域标注）:\n" + "\n".join(lines)


def img(b64):
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}


# ----------------------------- prompts --------------------------------------
# The memory prompts are GENERIC (task-agnostic) and fixed here. The JUDGE prompt
# belongs to the judge lane's built-in standard (watcher/link_task.py), not here. The Monitor
# lane owns TWO prompts because it does two jobs: NARRATION (tell the whole story
# of a window so a reader who never saw it can replay it) and TRIGGER (check the
# operator's rules against the same frames). Neither judges task progress, success
# or failure — that is the judge lane's alone.

NARRATION_PROMPT = """\
你在看一段双臂机器人操作任务的连续录像片段，时长约 {span:.1f} 秒。
{cams}
{stamps}
任务指令（只用来理解物体称呼，绝不要用指令推测画面里没有发生的事，也不要在叙述里
复述这句指令）：{instruction}

请把这段录像写成一份完整的过程叙述。硬性要求：
1. 只写画面里真实看得见的东西：哪只手臂/哪个夹爪、大约什么时候、对什么物体、
   做了什么、物体从哪里到了哪里、结果是抓住/放下/滑落/没碰到。
2. 按时间顺序讲，不要数图（不要写第1张、第2张）。要像在讲一件刚发生过的事：
   一开始……随后……大约三秒后……最后……。时间用画面上的真实时刻表示。
3. 事无巨细：物体的位置和姿态变化、夹爪开合、抓住/放下/滑落/碰撞、被遮挡、
   物体被挪到哪里、台面上还有哪些东西、动作快慢与停顿，凡能看出的都写。
4. 要让没看过这段录像的人，只读这段文字就能在头脑里重演出刚才发生了什么。
5. 特别地，夹爪里抓着一个物体和夹爪只是靠近物体必须分清：只有物体跟着夹爪一起
   离开桌面、并全程贴着夹爪移动，才能写抓起/夹住；只是靠近、悬在上方、擦过，
   就写接近/悬停/触碰。看不清这一点时明确写看不清，不要写成抓取。
6. 看不清、认不出、被遮挡的地方直接说看不清，绝对不要猜；不要评判任务成败，
   不要预测下一步。
7. 用连续段落写，不要列表，不要 JSON，不要输出逐帧状态表。
8. 先写一两句环境与台面布局（有哪些东西、大致在哪），再按时间展开动作。"""

TRIGGER_PROMPT = """\
你在核对一段双臂机器人操作录像的监视规则。
{cams}
{stamps}
同段录像的过程叙述（由另一次观察写成，可能有错，只能当线索，不能当依据）：
{narration}

监视规则（逐条核对画面；只有画面里明确看得见的才算命中，宁缺毋滥）：
{rules}

先逐条写一句画面依据（写不出依据就判为未命中），然后只输出一行 JSON：
{{"alerts":[{{"rule":"规则原文","note":"画面依据"}}],"seen":["这段画面里你确实看到的事实"]}}
没有任何命中时 alerts 为空数组。不要输出别的字段，不要评判任务成败。"""


# 历史合并台账 prompt 退居兼容面：它让模型按 T01>T02 槽位作答，实测把叙述写成
# 逐帧表格，且同一调用里的 evidence=direct 会被像素反证。新链路不使用。
LEDGER_PROMPT_LEGACY = 'MID_PROMPT = """\\\n你是机器人操作过程记录器，把一段三视角视频流转写成可供大脑判断与主判定复核的事实叙述。\n输入按图中 T01/{n:02d}→T{n:02d}/{n:02d} 和真实时间从旧到新排列；每张图包含同一时刻的 FRONT、LEFT WRIST、RIGHT WRIST。\n依次记录相邻时间点的夹爪与物体状态，共 {pairs} 个槽位。每个槽位使用后一张图的 T 编号和真实时间。\n每个槽位为 [转移, 真实时间, 动作阶段, 物体, 位置, 证据]。动作阶段使用：none 表示画面中操作状态保持；grasp 表示物体进入夹爪；carry 表示物体随夹爪移动；place 表示物体已与夹爪分离并在容器或支撑面中/上直接可见；drop 表示物体脱离夹爪并落在其他位置。机械臂实际操作的物体按类别、形状和比例综合识别，不只看颜色。\n只输出紧凑 JSON。description 用中文写 3-6 句，按以下顺序只陈述画面中真实发生的事实（不臆测坐标、不评判结果）：(1)主旨——一句点出本段时间画面里最关键的可见变化，点名左/右夹爪与物体；(2)过程——按时间顺序讲清抓取/搬运/放置/掉落：哪个夹爪、何物、从哪到哪、落到何处；(3)重点——出现物体掉落、夹爪接近但未夹取物体、长时间画面无操作变化、遮挡、物体身份存疑等值得注意的现象，用"注意："开头显式点名，没有则写"无异常"；(4)状态——本段结束时物体与夹爪的最新可见位置和在飞状态；(5)不确定——身份存疑、遮挡、时间不明等观察不确定处单独说明，没有则写"观察充分"。transitions 按时间顺序恰好填写 {pairs} 个槽位:\n{{"description":"本段操作过程的事实叙述","transitions":[["T01>T02","T02图中真实时间","none|grasp|carry|place|drop","短身份或null","短位置或null","direct|uncertain"]],"latest_change":"最后一个非none槽位的T编号或null"}}。"""'


def numbered_rules(rules):
    """规则清单逐条编号：条号进 prompt，命中回执按原文对号。"""
    return "\n".join("%d. %s" % (i, rule) for i, rule in enumerate(rules, 1))


def ledger_prompt(n, pairs, span, instruction=""):
    """历史合并台账 prompt 的构造面（兼容旧调用方）。"""
    return LEDGER_PROMPT_LEGACY.format(instruction=instruction, n=n, pairs=pairs,
                                       span=span)


def rules_block(rules):
    """监视规则清单（进 TRIGGER_PROMPT 的 rules 槽）。"""
    return numbered_rules(rules)


LONG_PROMPT = """\
你是机器人操作过程的长期记录压缩器。
旧长期记忆:
{previous}
待合并中期 JSON（旧→新）:
{mids}
按旧到新合并直接呈现的抓取、搬运、放置、掉落和最新可见位置；用新位置更新旧位置，并归一同一物体的异名。
保留 direct 证据等级；将其余观察不确定性汇总到 uncertain。
只输出紧凑 JSON:
{{"events":[{{"time":"真实时间或null","type":"grasp|carry|place|drop","object":"短身份","destination":"短位置或null","evidence":"direct"}}],"latest_direct":"一条最新直接事实或null","uncertain":["仅供日志展示的观察不确定项"]}}。"""


# ----------------------------- Monitor（2026-09 监视方案） -----------------------------
# Monitor = 与判定方式正交的独立监视通道；中期记忆是它的第一个实现。产出只走
# 邮件：阶段汇报（无异常=低等级 L3）发大脑、抄送自己进 run 自留信箱（watcher
# 判定上下文按「最新邮件」管理）；监视规则（如「看到小兔子出现要通知」）命中
# 时另发 `monitor_alert` 重要邮件（L1）。宁缺毋滥：规则只对画面事实负责，
# 不评判任务成败——成败判定永远是判定头的职权。

MONITOR_DEFAULT_REPORT_LEVEL = 3
MONITOR_DEFAULT_ALERT_LEVEL = 1
MONITOR_DEFAULT_ALERT_COOLDOWN_S = 60.0
MONITOR_MAX_RULES = 20
MONITOR_MAX_RULE_LEN = 200
# 观察窗口与触发节奏分开（2026-09 复核）：窗口 = 喂给模型看的录像时长，
# 节奏 = 每隔多久观察一次。窗口 > 节奏 即相邻观察重叠——跨越窗口边界的
# 动作至少被完整看到一次，而不是被切在两次观察中间。
MONITOR_DEFAULT_WINDOW_S = 15.0
MONITOR_DEFAULT_INTERVAL_S = 10.0
MONITOR_MIN_WINDOW_S = 2.0
MONITOR_MAX_WINDOW_S = 300.0
MONITOR_MAX_WINDOW_FRAMES = 120
# 采集帧率（抓一帧睡一秒）。窗口需要多少帧由它换算，不再由帧数反推时长。
CAPTURE_HZ = 1.0
# 叙述调用的 thinking 预算：叙述是主产物，比判定需要更多推理额度；监视核对
# 是窄问题（逐条规则看画面），预算小得多。
_NARRATION_BUDGET = 1024
_TRIGGER_BUDGET = 512
# 进程内保留的叙述条数（完整过程已逐封持久化到邮件 outbox/大脑）。
MID_TERMS_KEEP = 30
# 布局：grid = 前视时间网格 + 三视角细节图（默认）；panels = 历史全拼图布局。
MONITOR_DEFAULT_LAYOUT = monitor_frames.MONITOR_LAYOUT_GRID


def parse_watch_rules(text):
    """把操作员写的监视规则文本（一行一条）规整为规则列表（条数/字数封顶）。"""
    rules = []
    for line in str(text or "").splitlines():
        rule = line.strip()
        if rule:
            rules.append(rule[:MONITOR_MAX_RULE_LEN])
        if len(rules) >= MONITOR_MAX_RULES:
            break
    return rules


def trigger_prompt(rules, narration, cams, stamps):
    """监视核对调用的正文（TRIGGER_PROMPT 的四个槽）。"""
    return TRIGGER_PROMPT.format(cams=cams, stamps=stamps,
                              narration=narration, rules=rules_block(rules))


def _mid_alerts(text):
    """解析监视规则命中列表（缺字段/形状不符 = 无命中，容错不判死）。"""
    payload = _mid_payload(text)
    alerts = payload.get("alerts") if isinstance(payload, dict) else None
    if not isinstance(alerts, list):
        return []
    out = []
    for item in alerts:
        if not isinstance(item, dict):
            continue
        rule = str(item.get("rule") or "").strip()
        note = str(item.get("note") or "").strip()
        if rule:
            out.append({"rule": rule[:MONITOR_MAX_RULE_LEN],
                        "note": note[:MONITOR_MAX_RULE_LEN]})
    return out


def _mid_payload(text):
    """Parse the model's compact mid-term JSON, tolerating markdown fences."""
    value = (text or "").strip()
    start, end = value.find("{"), value.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        payload = json.loads(value[start:end + 1])
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _mid_ledger(text):
    """Read transitions from the raw machine memory used by Judge/long-term."""
    payload = _mid_payload(text)
    transitions = payload.get("transitions") if isinstance(payload, dict) else None
    if not isinstance(transitions, list):
        return None
    rows = []
    for item in transitions:
        if not isinstance(item, list) or len(item) < 6:
            continue
        action = str(item[2] or "none").strip().lower()
        if action not in {"none", "grasp", "carry", "place", "drop"}:
            continue
        rows.append({
            "time": str(item[1] or "").strip(),
            "action": action,
            "object": str(item[3]).strip() if item[3] is not None else "",
            "location": str(item[4]).strip() if item[4] is not None else "",
            "evidence": str(item[5] or "uncertain").strip().lower(),
        })
    return rows or None


def _mid_narrative(text):
    """Render a mid ledger as task-agnostic Chinese behavior narration.

    The normal path uses the natural description produced alongside transitions by
    the SAME VLM call. The deterministic transition renderer is compatibility and
    fault-containment for old ledgers or a missing description field. It performs no
    additional VLM call and makes no task-progress, success, mistake or intent judgement.
    """
    payload = _mid_payload(text)
    description = payload.get("description") if payload else None
    if isinstance(description, str) and description.strip():
        return description.strip()
    rows = _mid_ledger(text)
    if rows is None:
        return (text or "").strip()

    def clean(value, fallback):
        result = (value or "").replace("_", " ").strip()
        return result or fallback

    def clock(value):
        value = clean(value, "时间不明")
        # Full dates are useful across stored runs; short clock-only model output is
        # preserved as-is. Remove ISO's separator only to keep Chinese prose readable.
        return value.replace("T", " ")

    actions = []
    index = 0
    while index < len(rows):
        row = rows[index]
        if row["action"] == "none":
            index += 1
            continue

        end_index = index
        if row["action"] == "carry":
            # Repeated per-frame carry slots describe one continuous action. Collapse
            # only adjacent slots for the same named object; do not infer identity.
            while end_index + 1 < len(rows):
                following = rows[end_index + 1]
                if (following["action"] != "carry"
                        or following["object"] != row["object"]):
                    break
                end_index += 1

        final = rows[end_index]
        obj = clean(row["object"] or final["object"], "未识别物体")
        location = clean(final["location"], "位置不明")
        uncertain = any(r["evidence"] != "direct"
                        for r in rows[index:end_index + 1])
        maybe = "可能" if uncertain else ""
        uncertainty = "（观察不确定）" if uncertain else ""
        at = clock(row["time"])

        if row["action"] == "grasp":
            phrase = f"{at}，{maybe}抓取{obj}，位置为{location}{uncertainty}"
        elif row["action"] == "carry":
            if end_index > index:
                phrase = (f"{at} 至 {clock(final['time'])}，{maybe}持续搬运{obj}，"
                          f"最后可见于{location}{uncertainty}")
            else:
                phrase = f"{at}，{maybe}搬运{obj}，物体位于{location}{uncertainty}"
        elif row["action"] == "place":
            phrase = f"{at}，{maybe}将{obj}放置在{location}{uncertainty}"
        else:  # drop
            phrase = (f"{at}，{maybe}观察到{obj}从夹爪脱离并落在{location}"
                      f"{uncertainty}")
        actions.append(phrase)
        index = end_index + 1

    if not actions:
        return (f"{clock(rows[0]['time'])} 至 {clock(rows[-1]['time'])}，"
                "未观察到明确的抓取、搬运、放置或掉落行为。")

    last_action = max(i for i, row in enumerate(rows) if row["action"] != "none")
    if last_action < len(rows) - 1:
        actions.append(f"此后至 {clock(rows[-1]['time'])}，未观察到明确操作变化")
    return "；".join(actions) + "。"


def _spread_sample(items, limit):
    """Keep at most ``limit`` evenly-spaced items, including both endpoints."""
    values = list(items)
    if len(values) <= limit:
        return values
    return [values[round(i * (len(values) - 1) / (limit - 1))]
            for i in range(limit)]


def _timepoint_panel(snapshot, index, total):
    """Render one timestamped three-camera timepoint as an 800x800 JPEG.

    FRONT is 800x450. The two 4:3 wrist views are 400x300 each, exactly half the
    front width and joined without side bars. Camera labels, ordinal and the real
    Asia/Shanghai timestamp are all bound to the image pixels.
    """
    if not isinstance(snapshot, dict):
        return snapshot
    try:
        from PIL import Image, ImageDraw, ImageFont, ImageOps  # noqa: PLC0415

        try:
            font = ImageFont.truetype(
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 25)
            label_font = ImageFont.truetype(
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 18)
        except OSError:
            font = ImageFont.load_default()
            label_font = font

        def panel(camera, size, label):
            source = Image.open(io.BytesIO(base64.b64decode(snapshot[camera]))).convert("RGB")
            result = ImageOps.pad(source, size, method=Image.Resampling.LANCZOS,
                                  color=(15, 15, 15), centering=(0.5, 0.5))
            overlay = ImageDraw.Draw(result, "RGBA")
            box = overlay.textbbox((0, 0), label, font=label_font)
            overlay.rounded_rectangle((4, 4, box[2] - box[0] + 20,
                                       box[3] - box[1] + 18), radius=6,
                                      fill=(55, 62, 72, 225),
                                      outline=(255, 255, 255, 235), width=2)
            overlay.text((12, 10), label, font=label_font, fill="white",
                         stroke_width=1, stroke_fill="black")
            return result

        front = panel("front", (800, 450), "FRONT")
        left = panel("left", (400, 300), "LEFT WRIST")
        right = panel("right", (400, 300), "RIGHT WRIST")
        canvas = Image.new("RGB", (800, 800), (12, 12, 12))
        canvas.paste(front, (0, 0))
        canvas.paste(left, (0, 450))
        canvas.paste(right, (400, 450))
        draw = ImageDraw.Draw(canvas)
        timestamp = float(snapshot.get("ts") or time.time())
        value = datetime.fromtimestamp(timestamp, ZoneInfo("Asia/Shanghai"))
        real_time = (value.strftime("%Y-%m-%d %H:%M:%S.")
                     + f"{value.microsecond // 1000:03d}")
        label = f"T{index:02d}/{total:02d}  |  {real_time}"
        box = draw.textbbox((0, 0), label, font=font)
        x = (800 - (box[2] - box[0])) // 2
        y = 750 + (50 - (box[3] - box[1])) // 2 - box[1]
        draw.text((x, y), label, font=font, fill="white",
                  stroke_width=2, stroke_fill="black")
        output = io.BytesIO()
        canvas.save(output, format="JPEG", quality=86)
        return base64.b64encode(output.getvalue()).decode("ascii")
    except Exception:
        return snapshot.get("front", "")


# ---------------------- long-term memory replica (长期记忆副本) ---------------
# 长期记忆由大脑(System2)维护。平台侧文件是供小脑 judge/纠偏读取的只读副本；
# 大脑通过 long_memory_update 邮件更新它。MemoryLane 绝不写该副本，也不产生
# tier=long 邮件。bridge_write 只供 server 邮件接收端在 flock 下原子落盘。

# 空桥文件时的占位文案（沿用旧进程内语义的两条）：按 子步首段/续段 区分。
LONG_MEMORY_START_PLACEHOLDER = "(还没有长期记忆——任务刚开始。)"
LONG_MEMORY_STEP_PLACEHOLDER = "(还没有长期记忆——当前子步刚开始。)"


def _bridge_lock_path(txt_path):
    """锁文件与正文并排：<scope>.txt → <scope>.lock（非常规后缀时退化为追加 .lock）。"""
    txt = str(txt_path)
    if txt.endswith(".txt"):
        return str(Path(txt).with_suffix(".lock"))
    return txt + ".lock"


@contextlib.contextmanager
def _flocked(lock_path):
    """file_lock.flock 排他锁上下文（跨进程串行；flock 绑定 open 描述符，同进程
    不同线程各自 open 也互斥）。读写统一 LOCK_EX——临界区只有几毫秒的文件操作。
    进程消亡时 OS 自动释放，持锁方崩溃不会留下死锁。"""
    with open(lock_path, "a", encoding="utf-8") as handle:
        file_lock.flock(handle, file_lock.LOCK_EX)
        try:
            yield
        finally:
            file_lock.flock(handle, file_lock.LOCK_UN)


def _read_meta_unlocked(meta_path):
    try:
        with open(meta_path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def bridge_read(txt_path, meta_path, lock_path=None):
    """桥文件读（flock 包住）：返回 (text, meta)。文件缺失/元数据损坏 = ("", {})
    ——调用方自行把空文本翻译成占位文案。正文与 meta 是两个文件，读者一律走锁，
    因此永远见到同一版本的一对。从未写过的 scope：正文不存在即空文档，连
    目录/锁文件都不碰——纯读不落盘，一次 GET 不会污染任务级目录。"""
    lock_path = lock_path or _bridge_lock_path(txt_path)
    if not os.path.exists(str(txt_path)):
        return "", {}
    with _flocked(lock_path):
        try:
            with open(txt_path, "r", encoding="utf-8") as handle:
                text = handle.read()
        except OSError:
            text = ""
        meta = _read_meta_unlocked(meta_path)
    return text, meta


def _atomic_replace(path, text):
    """同目录临时文件 + os.replace：任何时刻读者只见到完整旧版或完整新版。"""
    fd, tmp = tempfile.mkstemp(dir=str(Path(path).parent), prefix=".longmem-tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def bridge_write(txt_path, meta_path, text, updated_by, lock_path=None):
    """桥文件写（flock 包住的 read-modify-write）：先读既有 meta，seq 续递增——
    另一侧（大脑/小脑）此前的版本号不会被重置。正文与 meta 各自原子落盘。
    返回 (prev_seq, new_meta)。"""
    lock_path = lock_path or _bridge_lock_path(txt_path)
    with _flocked(lock_path):
        meta = _read_meta_unlocked(meta_path)
        try:
            prev_seq = int(meta.get("seq") or 0)
        except (TypeError, ValueError):
            prev_seq = 0
        new_meta = {"seq": prev_seq + 1, "updated_by": updated_by,
                    "updated_at": time.time()}
        _atomic_replace(txt_path, text)
        _atomic_replace(meta_path, json.dumps(new_meta, ensure_ascii=False) + "\n")
    return prev_seq, new_meta


# ----------------------------- the memory lane -------------------------------
class MemoryLane:
    """Mid/long-term memory lane shared by every watcher (contract §分层模型).

    `frame_provider(n) -> [snapshot]` abstracts the frame source: the Link
    watcher passes a view of its own 3-camera capture buffer; the standalone
    runner passes a buffer it fills itself. Everything else — cadence,
    pause-awareness, K3 calls, events, progress mails — is one implementation.

    State sharing (the judge lane reads memory for prompts and the terminal
    report): mutate `mid_terms` IN PLACE only, guard `long_term` reads with
    lt_lock (or use the snapshot helpers).

    长期记忆副本（§分层模型）：`long_memory_file`/`long_meta_file` 给定时长记忆
    改读平台副本（scope=root task_id，大脑单写，flock+原子落盘）；
    默认 None = 旧的进程内长记忆（单测/独立运行兼容）。切子步
    （set_instruction）两种模式都**不再**清空长期记忆——它是任务级资产，
    跨子步持久；mid_terms 照旧清零，epoch 防 stale 机制照旧只管 mid。
    """

    def __init__(self, *, instruction, mid_term_s=10.0, mid_frames=10,
                 long_term_midterms=3, vlm_base_url, vlm_model, vlm_api_key,
                 thinking, robot_address, stop_file, pause_file=None,
                 hold_file=None,
                 frame_provider, mailer=None, task_id="", brain_id="brain",
                 instance_id="default", started_at=None, event_log=None,
                 instruction_context=None,
                 long_memory_file=None, long_meta_file=None,
                 # 叙述连续性：上一段的叙述带进下一段（跨窗口不重复讲、状态对得上）。
                 # 缺省关 = 每段独立（进程内旧链路与单测行为照旧）。
                 history_continuity=False,
                 # Monitor（2026-09 监视方案）：监视规则、邮件等级、发件人身份
                 # 与抄送附加——进程内旧链路（Link）全缺省 = 行为照旧。
                 watch_rules=(), report_level=MONITOR_DEFAULT_REPORT_LEVEL,
                 alert_level=MONITOR_DEFAULT_ALERT_LEVEL,
                 alert_cooldown_s=MONITOR_DEFAULT_ALERT_COOLDOWN_S,
                 from_name="", from_addr="", to_name="", cc=(),
                 # 本体感受事实（机械测量）随叙述下发：夹爪开合与关节运动是关节
                 # 状态里的真值，实测能把"夹爪靠近"被写成"已经抓起"这类机械层面
                 # 的错误断言消掉。关掉 = 退回纯画面口径。
                 state_facts=True,
                 # 观察窗口与触发节奏分开（2026-09 复核）：window_s = 一次观察看
                 # 多长的录像，interval_s = 多久观察一次；window_s > interval_s 时
                 # 相邻观察重叠。layout 选画面布局，details 选三视角细节图张数。
                 window_s=None, interval_s=None,
                 layout=MONITOR_DEFAULT_LAYOUT, details=None, output_locale=DEFAULT_OUTPUT_LOCALE):
        self.instruction = instruction
        self.output_locale = output_locale
        # 触发节奏与观察窗口解耦：mid_term_s 是历史参数名（= 观察节奏），
        # interval_s 是它的新名字；两者都给时以 interval_s 为准。窗口缺省=节奏
        # （不重叠），监视进程会显式给出可重叠的默认值。
        self.mid_term_s = float(mid_term_s if interval_s is None else interval_s)
        self.interval_s = self.mid_term_s
        window = self.mid_term_s if window_s is None else float(window_s)
        self.window_s = max(MONITOR_MIN_WINDOW_S, min(MONITOR_MAX_WINDOW_S, window))
        self.layout = (layout if layout in monitor_frames.MONITOR_LAYOUTS
                       else MONITOR_DEFAULT_LAYOUT)
        self.details = (monitor_frames.MAX_DETAIL_PANELS if details is None
                        else max(0, int(details)))
        # mid_frames 是旧链路的帧数上限，保留属性以免旧调用方读不到；观察窗口
        # 现在按秒换算（见 run），不再用它裁剪。
        self.mid_frames = int(mid_frames)
        self.long_term_midterms = int(long_term_midterms)
        self.vlm_base_url = vlm_base_url
        self.vlm_model = vlm_model
        self.vlm_api_key = vlm_api_key
        # thinking(lane) -> bool, lane in {"mid", "long"}.
        self._thinking = thinking
        self.robot_address = robot_address
        self.stop_file = Path(stop_file)
        self.pause_file = Path(pause_file) if pause_file else None
        # hold 哨兵（/tmp/vla_hold_<task_id>）：人工辅助确认 mistake 后的物理悬停。
        # 中/长程总结通道与判定派发一样，悬停期间应暂停（不烧 VLM 调用），
        # 故 _pause_active 同时读两个哨兵（见该方法注释）。
        self.hold_file = Path(hold_file) if hold_file else None
        self._frame_provider = frame_provider
        self.mailer = mailer
        self.task_id = task_id
        self.brain_id = brain_id
        self.instance_id = instance_id
        self.started_at = started_at if started_at is not None else time.time()
        self._log = event_log or log
        self.long_term = LONG_MEMORY_START_PLACEHOLDER
        self.lt_lock = threading.Lock()
        self.mid_terms = []
        self._instruction_epoch = 0
        self._instruction_context = dict(instruction_context or {})
        self._mid_failures = 0
        self._mid_seq = 0
        # 长期记忆桥（文件桥；None = 进程内旧行为）。scope 恢复自正文文件名
        # <scope>.txt —— 文件命名约定在 bridge helpers 处是单一事实源。
        self._long_txt = Path(long_memory_file) if long_memory_file else None
        self._long_meta = (Path(long_meta_file) if long_meta_file else
                           self._long_txt.with_suffix(".meta.json")
                           if self._long_txt is not None else None)
        self._long_lock = (_bridge_lock_path(self._long_txt)
                           if self._long_txt is not None else None)
        self._long_scope = self._long_txt.stem if self._long_txt is not None else None
        # Monitor 附加（独立监视进程形态）：规则表与每规则告警冷却；身份/抄送
        # 装饰进每一封邮件（from_name/from_addr/to_name/cc/level，规范 v1 加法）。
        self.watch_rules = list(watch_rules or ())
        self.history_continuity = bool(history_continuity)
        self.state_facts = bool(state_facts)
        def _level(value, fallback):
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                return fallback
            return parsed if parsed in (1, 2, 3) else fallback
        self.report_level = _level(report_level, MONITOR_DEFAULT_REPORT_LEVEL)
        self.alert_level = _level(alert_level, MONITOR_DEFAULT_ALERT_LEVEL)
        try:
            self.alert_cooldown_s = max(0.0, float(alert_cooldown_s))
        except (TypeError, ValueError):
            self.alert_cooldown_s = MONITOR_DEFAULT_ALERT_COOLDOWN_S
        self._alert_fired_at = {}
        self.from_name = str(from_name or "").strip()
        self.from_addr = str(from_addr or "").strip()
        self.to_name = str(to_name or "").strip()
        self.cc = [dict(item) for item in (cc or ()) if isinstance(item, dict)]

    def long_term_snapshot(self):
        # 桥模式：从共享桥文件读（大脑可能刚写过；空文件回占位文案，与旧
        # 进程内语义下的显示对齐）。读失败不能判死 judge——回占位。
        if self._long_txt is not None:
            try:
                text, _, _ = self._bridge_long_state()
                return text
            except Exception:
                return self._long_placeholder()
        with self.lt_lock:
            return self.long_term

    def mid_term_snapshot(self, limit=3):
        with self.lt_lock:
            return list(self.mid_terms[-limit:])

    def set_instruction(self, instruction, *, instruction_context=None):
        """Start a fresh memory ledger when a plan advances to another sub-step.

        A summary request for the previous step may still be in flight. The epoch
        lets run() discard that stale result instead of appending it to the new
        step's evidence.

        中期记忆叙述属于整个 L2/L3 长程任务执行过程，切 L1/L2 子步时保留；
        epoch 只用于丢弃切换瞬间仍在途的旧指令摘要。长期副本也跨子步持久。
        """
        with self.lt_lock:
            self._instruction_context = dict(instruction_context or {})
            if instruction == self.instruction:
                return
            self.instruction = instruction
            self._instruction_epoch += 1
            self._mid_failures = 0

    def _run_watch(self, instruction, mid_seq, narration, snapshots, observation, *, instruction_context=None):
        """监控触发：拿规则去核对同一段画面（与叙述完全独立的第二次调用）。

        叙述只当线索进 prompt、不当依据——核对调用自己拿着画面，于是写错的叙述
        编不出告警，而叙述漏掉的现象仍可能被规则抓到。本方法的失败只记日志：
        监控塌了不能影响已经发出去的叙述。
        """
        try:
            content = [img(body) for body in observation["images"]]
            content.append({"type": "text", "text": monitor_frames.trigger_body(
                observation["kind"], observation["details"], snapshots,
                rules_block(self.watch_rules), narration)})
            outcome = self._summary_call("mid", content, budget=_TRIGGER_BUDGET,
                                         json_object=True)
            if outcome is None:
                return  # stop 哨兵骑缝：本次核对作废，不算失败
            text, infer_s, finish = outcome
            hits = _mid_alerts(text)
            self._log({"phase": "monitor_trigger", "rules": len(self.watch_rules),
                       "alerts": len(hits), "infer_s": infer_s, "finish": finish})
            self._maybe_alert(hits, instruction, mid_seq, narration,
                              instruction_context=instruction_context, observation=observation)
        except Exception as exc:
            self._log({"phase": "monitor_trigger_error",
                       "error": f"{type(exc).__name__}: {str(exc)[:120]}"})

    def _maybe_alert(self, hits, instruction, mid_seq, summary, *, instruction_context=None, observation=None):
        """监视命中的冷却与派发入口（hits 是已解析的命中列表）。

        本段所有命中合并一封 monitor_alert（重要档），逐规则冷却——同一规则在
        冷却窗内重复出现不再刷屏（规则反映的多是持续状态，如「小兔子在场」会
        连段命中）。只记发出的，被冷却压掉的命中不推进冷却钟。解析与派发分家：
        命中从哪来（独立触发调用）不改变冷却语义。
        
        兼容面：老调用方传的是台账原文——字符串按 _mid_alerts 解析，保住旧语义。
        """
        if isinstance(hits, str):
            hits = _mid_alerts(hits)
        if not hits or self.mailer is None:
            return
        now = time.monotonic()
        fresh = []
        for hit in hits:
            if now - self._alert_fired_at.get(hit["rule"], -1e9) \
                    < self.alert_cooldown_s:
                continue
            self._alert_fired_at[hit["rule"]] = now
            fresh.append(hit)
        if not fresh:
            return
        self._send_monitor_mail(
            self._alert_mail(fresh, instruction, mid_seq, summary,
                             instruction_context=instruction_context, observation=observation),
            "monitor_alert_mail")

    # ------------------------- 长期记忆桥（文件桥模式） -------------------------
    def _long_placeholder(self):
        """空桥文件的 previous/snapshot 占位：子步首段（尚未切过子步）= 任务级，
        续段 = 子步级——旧进程内语义的两条文案按同一规则落位。"""
        if self._instruction_epoch > 0:
            return LONG_MEMORY_STEP_PLACEHOLDER
        return LONG_MEMORY_START_PLACEHOLDER

    def _bridge_long_state(self):
        """读桥当前状态：(供 prompt 的 previous 文本, 原始文本, meta.seq)。
        空正文 → previous 用占位文案；原始文本与 seq 留给竞态检重试用。"""
        raw, meta = bridge_read(self._long_txt, self._long_meta, self._long_lock)
        try:
            seq = int(meta.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        return (raw if raw.strip() else self._long_placeholder()), raw, seq

    def _long_prompt_content(self, previous, mids, instruction):
        return [{"type": "text", "text": LONG_PROMPT.format(
            instruction=instruction, previous=previous,
            mids="\n---\n".join(f"[段{i+1}] {m}" for i, m in enumerate(mids)))}]

    def _summary_call(self, lane, content, *, budget, json_object=False):
        """中期/长期摘要的一次 K3 调用：与判定最大并行数解耦的失败语义。

        返回 (text, infer_s, finish)；stop 哨兵在调用/重试间隙出现时返回 None
        （本段作废，不算失败，run() 顶部循环自然退出）；三次瞬断皆败抛出最后
        一次异常，回到 run() 既有的「记失败 + 下段宽历史修复」路径。重试间隙
        照查暂停（含 hold）：等过暂停原地续跑，节奏随暂停后移，无新增调用。
        """
        final_text = content[-1]
        language = output_language_instruction(self.output_locale, "all human-readable output text")
        content = [*content[:-1], {**final_text, "text": final_text["text"] + "\n\n" + language}]
        last_error = None
        for _ in range(_SUMMARY_ATTEMPTS):
            try:
                return k3_call(self.vlm_base_url, self.vlm_model, self.vlm_api_key,
                               content, budget=budget, thinking=self._thinking(lane),
                               timeout=_SUMMARY_TIMEOUT_S, json_object=json_object)
            except Exception as exc:
                last_error = exc
                if self.stop_file.exists():
                    return None
                if not _summary_retryable(exc):
                    raise
                if self._pause_checkpoint():  # 暂停等待期间 stop 出现 → 本段作废
                    return None
                if self._sleep_or_stop(_SUMMARY_RETRY_BACKOFF_S, pause_aware=False):
                    return None
        raise last_error

    def _long_call(self, previous, mids, instruction):
        outcome = self._summary_call(
            "long",
            self._long_prompt_content(previous, mids, instruction),
            budget=512)
        if outcome is None:
            return None  # stop 骑缝：本次压缩作废（_long_compress 的 None 语义）
        text, infer_s, finish = outcome
        text = text.strip()
        if not text:
            raise ValueError("empty long summary")
        return text, infer_s, finish

    def _long_compress(self, mids, epoch, instruction):
        """一次长期压缩（含 K3 调用；调用方已确认 ready）。返回
        {"text","infer_s","finish","meta","epoch_changed"}；放弃本次压缩返回
        None（进程内：stale；桥：撞 seq 重试仍过期，mid_terms 保留不删；
        stop 哨兵骑缝出现亦放弃，不算失败）。

        平台桥模式下大脑是唯一长期记忆写方，本方法直接跳过；非桥独立运行模式
        保留旧的本地压缩行为，避免破坏 standalone 调试用途。
        """
        if self._long_txt is not None:
            self._log({"phase": "long_summary_skipped", "reason": "brain_owned"})
            return None
        if self._long_txt is None:
            with self.lt_lock:
                previous = self.long_term
            long_outcome = self._long_call(previous, mids, instruction)
            if long_outcome is None:
                return None  # 放弃本次压缩（stop 骑缝）；ready 按本段重算
            long_text, infer_s, finish = long_outcome
            with self.lt_lock:
                if epoch != self._instruction_epoch:
                    self._log({"phase": "long_summary_stale", "summary": long_text})
                    return None
                self.long_term = long_text
                del self.mid_terms[:len(mids)]
            return {"text": long_text, "infer_s": infer_s, "finish": finish,
                    "meta": None, "epoch_changed": False}
        return None

    def _pause_active(self):
        # pause ∪ hold：pause 是操作员手动暂停（server /pause），
        # hold 是人工辅助确认 mistake 后的悬停（Batch 3 起判定头只写 hold）。
        # 两个哨兵任一存在，中/长程总结都暂停——否则纠偏等待期总结通道
        # 会继续烧 VLM 调用（与 watcher 判定派发的 _pause_active 语义对齐）。
        return ((self.pause_file is not None and self.pause_file.exists())
                or (self.hold_file is not None and self.hold_file.exists()))

    def _pause_checkpoint(self):
        """Wait without consuming a summary interval while a dialog is open.

        A pause can arrive after the cadence sleep or while a model call is in
        flight.  Callers use this before fetch/inference and before publishing
        results so an input dialog never leaks a mid-summary event.
        """
        while self._pause_active():
            if self.stop_file.exists():
                return True
            time.sleep(0.1)
        return self.stop_file.exists()

    def _sleep_or_stop(self, seconds, pause_aware=True):
        """Sleep in 0.5s ticks; stop-file -> True (caller exits). Pause-aware: ticks
        during a pause don't count toward the mid-term budget, so a hold shifts the
        summary cadence by the held time (the frames from a held period are all the
        same static scene anyway)."""
        end = time.time() + seconds
        while time.time() < end:
            if self.stop_file.exists():
                return True
            if pause_aware and self._pause_active():
                end += 0.5  # a paused tick doesn't count toward the budget
            time.sleep(0.5)
        return False

    def _progress_mail(self, tier, summary, **extra):
        """构造发往大脑的 progress 邮件信封（mid/long 两路共用同一版式）。

        原本 run() 里中期观察与阶段性总结各写一份逐字同构的信封骨架
        （in_reply_to/from/to/subject/event/status/tier/summary/elapsed_s），
        真实差异只有三处：tier、摘要正文、subject 后缀（随 tier 走），以及
        各自的附加字段——附加字段经 extra 透传，由调用方自行决定：
        mid 带 instruction/memory_scope（无桥文件时回退 task_id）/mid_seq；
        long 仅在 meta 存在时补 memory_scope/seq（见 run() 内调用点）。
        """
    def _mail_decorations(self, level):
        """Monitor 规范扩展（昵称/通讯地址/抄送/等级）的一次性附加——三档邮件
        （mid/long 阶段汇报、monitor_alert 告警）同款式。缺省留空即不下发。"""
        deco = {}
        if level in (1, 2, 3):
            deco["level"] = int(level)
        if self.from_name:
            deco["from_name"] = self.from_name
        if self.from_addr:
            deco["from_addr"] = self.from_addr
        if self.to_name:
            deco["to_name"] = self.to_name
        if self.cc:
            deco["cc"] = [dict(item) for item in self.cc]
        return deco

    def _mail_target(self, context=None):
        """只抄录已有指令上下文，不从文字或发送时间猜测步骤身份。"""
        if context is None:
            with self.lt_lock:
                context = dict(self._instruction_context)
        return {key: context[key] for key in ('step_id', 'goal_id', 'correction_episode')
                if context.get(key) is not None}

    def _alert_mail(self, hits, instruction, mid_seq, summary, *, instruction_context=None, observation=None):
        """监视规则命中的重要邮件（event=monitor_alert，默认 L1 唤醒档）：
        一次周期把本段全部命中合并一封，附被抄送方上下文所需的 instruction/
        mid_seq/summary，subject 点首条规则。"""
        first = hits[0]["rule"]
        locale = fixed_output_locale(self.output_locale)
        if locale == "en-US":
            suffix = f" (+{len(hits) - 1} more)" if len(hits) > 1 else ""
            subject = f"Monitor alert: {first[:48]}{suffix}"
        elif locale == "ja-JP":
            suffix = f"（ほか {len(hits) - 1} 件）" if len(hits) > 1 else ""
            subject = f"監視アラート：{first[:48]}{suffix}"
        else:
            suffix = f" 等{len(hits)}条" if len(hits) > 1 else ""
            subject = f"监视提醒：{first[:48]}{suffix}"
        envelope = {
            "in_reply_to": self.task_id,
            "from": f"cerebellum:{self.instance_id}",
            "to": self.brain_id,
            "subject": subject,
            "event": "monitor_alert",
            "status": "in_progress",
            "tier": "mid",
            "alerts": hits,
            "instruction": instruction,
            "memory_scope": self._long_scope or self.task_id,
            "mid_seq": mid_seq,
            "summary": summary,
            "elapsed_s": round(time.time() - self.started_at, 1),
        }
        envelope.update(self._mail_decorations(self.alert_level))
        envelope.update(self._mail_target(instruction_context))
        if observation is not None:
            envelope.update(monitor_frames.mail_evidence(observation))
            envelope.update({key: observation[key] for key in
                             ("period", "evidence_refs", "raw_frame_count", "rendered_grid_frames")
                             if key in observation})
        return envelope

    def _send_monitor_mail(self, envelope, phase):
        if self.mailer is None:
            return
        mailed = self.mailer.send(envelope)
        cc_note = [f"{c.get('name')}:{c.get('status')}"
                   for c in (mailed.get("cc_status") or [])]
        self._log({"phase": phase, "event": envelope.get("event"),
                   "level": envelope.get("level"),
                   "status": mailed["status"],
                   "cc": cc_note or None})

    def _progress_mail(self, tier, summary, **extra):
        """构造发往大脑的 progress 邮件信封（mid/long 两路共用同一版式）。

        原本 run() 里中期观察与阶段性总结各写一份逐字同构的信封骨架
        （in_reply_to/from/to/subject/event/status/tier/summary/elapsed_s），
        真实差异只有三处：tier、摘要正文、subject 后缀（随 tier 走），以及
        各自的附加字段——附加字段经 extra 透传，由调用方自行决定：
        mid 带 instruction/memory_scope（无桥文件时回退 task_id）/mid_seq；
        long 仅在 meta 存在时补 memory_scope/seq（见 run() 内调用点）。
        Monitor 扩展：阶段汇报统一使用低等级，
        发件人昵称/地址与抄送经 _mail_decorations 附加。"""
        locale = fixed_output_locale(self.output_locale)
        if locale == "en-US":
            suffix = "Mid-term observation" if tier == "mid" else "Progress summary"
            subject = f"Re: task: {self.instruction[:60]} ({suffix})"
        elif locale == "ja-JP":
            suffix = "途中経過" if tier == "mid" else "進捗まとめ"
            subject = f"{suffix}：{self.instruction[:60]}"
        else:
            suffix = "中期观察" if tier == "mid" else "阶段性总结"
            subject = f"任务回复：{self.instruction[:60]}（{suffix}）"
        envelope = {
            "in_reply_to": self.task_id,
            "from": f"cerebellum:{self.instance_id}",
            "to": self.brain_id,
            "subject": subject,
            "event": "progress",
            "status": "in_progress",
            "tier": tier,
            "summary": summary,
            "elapsed_s": round(time.time() - self.started_at, 1),
        }
        envelope.update(self._mail_decorations(self.report_level))
        if tier == "mid":
            envelope.update(self._mail_target(extra.pop('instruction_context', None)))
        envelope.update(extra)
        return envelope

    def run(self):
        """The summarizer loop — identical cadence/semantics to the lane that used
        to live inside watcher.py. Returns when the stop sentinel appears."""
        while not self.stop_file.exists():
            if self._sleep_or_stop(self.interval_s, pause_aware=True):
                return
            if self._pause_checkpoint():
                return
            try:
                # Frame fetch / state fetch / prompt build are ALL inside the try: one
                # timeout anywhere in the iteration logs and continues, never kills the lane.
                # A failed interval is not forgotten: the next normal cadence reads a
                # wider history (up to the 30-frame capture buffer) and still makes
                # only ONE summary call. This repairs gaps without a retry loop.
                # 窗口长度决定要多少帧（旧实现由帧数反推时长）：window_s 秒按
                # CAPTURE_HZ 换算，失败段按更宽历史修复（不是重试）。
                requested = int(round(self.window_s * CAPTURE_HZ)) + 1
                if self._mid_failures:
                    requested *= 1 + self._mid_failures
                requested = max(2, min(requested, MONITOR_MAX_WINDOW_FRAMES))
                raw_snapshots = list(self._frame_provider(requested))
                if self._pause_checkpoint():
                    continue
                snapshots = list(raw_snapshots)
                if len(snapshots) < 2:
                    with self.lt_lock:
                        self._mid_failures = min(self._mid_failures + 1, 2)
                    self._log({"phase": "mid_window_void", "reason": "insufficient_frames"})
                    continue
                with self.lt_lock:
                    instruction, epoch = self.instruction, self._instruction_epoch
                    instruction_context = dict(self._instruction_context)
                window_s = (float(snapshots[-1].get("ts") or 0.0)
                            - float(snapshots[0].get("ts") or 0.0))
                # 曝光门：全黑窗口（录到的暗场真实存在）编不出事实，却会编出看起来
                # 很确定的叙述——直接作废本段并留痕，比烧一次调用诚实。
                mean_luma, dark_luma = monitor_frames.exposure(snapshots)
                if mean_luma < monitor_frames.DARK_LUMA_THRESHOLD:
                    self._log({"phase": "mid_window_void", "reason": "too_dark",
                               "repair_history_expanded": True,
                               "frames": len(snapshots),
                               "luma": round(mean_luma, 1),
                               "darkest": round(dark_luma, 1)})
                    with self.lt_lock:
                        self._mid_failures = min(self._mid_failures + 1, 2)
                    continue
                # 画面布局/负载预算由 monitor_frames 决定：前视时间网格负责时序，
                # 三视角细节图负责夹爪与物体；两者都进同一次叙述调用。
                observation = monitor_frames.observation(
                    snapshots, layout=self.layout, details=self.details)
                content = [img(body) for body in observation["images"]]
                # 机械事实要在叙述正文之前给出：模型先拿到"夹爪这段有没有动过"，
                # 再去画面里找"动的是哪只手、动的是什么"。没有本体感受的部署
                # （纯相机记录）这里返回空串，prompt 逐字退回原样。
                measured = (monitor_frames.state_facts(snapshots)
                            if self.state_facts else "")
                transitions = (monitor_frames.state_transitions(snapshots)
                               if self.state_facts else "")
                with self.lt_lock:
                    recent = list(self.mid_terms[-1:])
                content.append({"type": "text", "text": monitor_frames.narration_body(
                    observation["kind"], observation["details"], window_s,
                    instruction, snapshots, recent=recent,
                    history_continuity=self.history_continuity, facts=measured)})
                if self._pause_checkpoint():
                    continue
                # 叙述调用不受判定最大并行数影响：网关被 judge 并发打满、请求排队
                # 本是常态，墙钟预算放宽 + 瞬断就地重试（见 _summary_call）。叙述是
                # 自由文本，不再要求 JSON 台账。
                mid_outcome = self._summary_call("mid", content,
                                                 budget=_NARRATION_BUDGET)
                if mid_outcome is None:
                    continue  # stop 哨兵在调用间隙出现：本段作废，顶部循环退出
                mid_summary, infer_s, finish = mid_outcome
                if self._pause_active():
                    # The call started before the dialog.  Its result is
                    # intentionally discarded rather than published in pause.
                    continue
                mid_summary = mid_summary.strip()
                if not mid_summary:
                    raise ValueError("empty narration")
                if self._pause_active():
                    continue
                with self.lt_lock:
                    if epoch != self._instruction_epoch:
                        self._log({"phase": "mid_summary_stale", "summary": mid_summary})
                        continue
                    # 叙述本身就是判定与长期压缩消费的文本：自留信箱把 summary 当
                    # 证据（缺 ledger 时的既有回退），判定投影函数对散文返回空证据集——
                    # 也就是说散文只作上下文，不会冒充 decision-grade 事件。
                    self.mid_terms.append(mid_summary)
                    # 本地只需保留近期上下文；完整过程已经逐封持久化到邮件 outbox/大脑。
                    del self.mid_terms[:-MID_TERMS_KEEP]
                    self._mid_seq += 1
                    mid_seq = self._mid_seq
                    self._mid_failures = 0
                if self._pause_active():
                    continue
                self._log({"phase": "mid_summary", "count": len(self.mid_terms),
                           "frames": observation["frames"],
                           "source_frames": len(raw_snapshots),
                           "images": len(content) - 1,
                           "layout": observation["kind"],
                           "payload_bytes": observation["bytes"],
                           "window_s": round(window_s, 1), "infer_s": infer_s,
                           "finish": finish, "summary": mid_summary,
                           # 机械自检（不需要第二个模型）：夹爪全程没动过的手臂，
                           # 叙述里仍出现抓取断言 = 机械反证条数。0 是常态；持续 >0
                           # 说明本体感受提示没有被模型采纳。
                           "mech_false_grips": (monitor_checks.count(
                               mid_summary, transitions) if transitions else None),
                           "measured_facts": measured or None})
                # Mail the mid-term summary too (not just the long-term) — gives the brain
                # ~10s progress updates instead of waiting ~30s for the long-term compression.
                if self.mailer is not None:
                    # 阶段汇报=低等级常态件（Monitor 定调 2026-09）。被抄送方
                    # （watcher 判定上下文）按 summary 读：信箱读口的 ledger 优先、
                    # 缺 ledger 回退 summary 的既有语义正好承接叙述。
                    # 无桥文件（进程内长记忆）时 _long_scope 为 None，回退 task_id。
                    self._send_monitor_mail(self._progress_mail(
                        "mid", mid_summary, instruction=instruction,
                        memory_scope=self._long_scope or self.task_id,
                        mid_seq=mid_seq, window_s=round(window_s, 1),
                        instruction_context=instruction_context,
                        observed_from=(observation.get("period", {}).get("observed_from")
                                        if observation.get("period") else snapshots[0].get('ts')),
                        observed_at=(observation.get("period", {}).get("observed_at")
                                      if observation.get("period") else snapshots[-1].get("ts")),
                        period=dict(observation.get("period") or {}),
                        evidence_refs=dict(observation).get("evidence_refs", []),
                        raw_frame_count=observation.get("raw_frame_count", len(snapshots)),
                        rendered_grid_frames=observation.get("rendered_grid_frames"),
                        observation_epoch=(f"{self.task_id}:{epoch}:mid:{mid_seq}"),
                        layout=observation["kind"], **monitor_frames.mail_evidence(observation)),
                        "monitor_progress_mail")
                # 监控触发是另一次独立调用（能力解耦）：规则核对拿着同一段画面，
                # 叙述只当线索。无论有没有邮件信箱都跑——命中与信箱无关。
                if self.watch_rules:
                    self._run_watch(instruction, mid_seq, mid_summary,
                                    snapshots, observation, instruction_context=instruction_context)
            except Exception as exc:
                with self.lt_lock:
                    self._mid_failures = min(self._mid_failures + 1, 2)
                self._log({"phase": "mid_summary_error", "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
                continue
            # Long lane disabled (long_term_midterms <= 0): mid summaries keep
            # accumulating and mailing; compression never fires.
            with self.lt_lock:
                ready = self._long_txt is None and 0 < self.long_term_midterms <= len(self.mid_terms)
                mids = list(self.mid_terms[:self.long_term_midterms]) if ready else []
                instruction, epoch = self.instruction, self._instruction_epoch
            if ready:
                try:
                    outcome = self._long_compress(mids, epoch, instruction)
                    if outcome is None:
                        continue
                    long_text = outcome["text"]
                    meta = outcome.get("meta") or {}
                    event = {"phase": "long_summary", "infer_s": outcome["infer_s"],
                             "finish": outcome["finish"], "summary": long_text}
                    # 桥模式：带上桥版本号，大脑凭 seq 对账「这次压缩推进到桥的哪个
                    # 版本」；epoch_changed = 压缩期间切过子步（产物仍入桥，仅 mid
                    # 记账未删）。
                    if meta:
                        event["seq"] = meta.get("seq")
                        event["epoch_changed"] = outcome["epoch_changed"]
                    self._log(event)
                    # Mail the brain a stage summary while the task runs (one fire per
                    # long-term compression, ~every 30s). Spool-always; POSTed only if
                    # a brain url is set. Same progress envelope as the mid mail.
                    if self.mailer is not None:
                        envelope = self._progress_mail("long", long_text)
                        # Legacy standalone only: bridge mode never enters this branch.
                        if meta:
                            envelope["memory_scope"] = self._long_scope
                            envelope["seq"] = meta.get("seq")
                        self._send_monitor_mail(envelope, "monitor_progress_mail")
                except Exception as exc:
                    self._log({"phase": "long_summary_error", "error": f"{type(exc).__name__}: {str(exc)[:120]}"})


# ---------------------- standalone runner (attached lanes) -------------------
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instruction")
    parser.add_argument("--output-locale", choices=OUTPUT_LANGUAGES, default=DEFAULT_OUTPUT_LOCALE)
    parser.add_argument("--task", default="")
    parser.add_argument("--robot-address", default=os.environ.get("CEREBELLUM_MOTION_ADDR", "127.0.0.1:50055"))
    parser.add_argument("--stop-file", default=os.environ.get("VLA_STOP_FILE", "/tmp/vla_stop"))
    parser.add_argument("--pause-file", default=os.environ.get("VLA_PAUSE_FILE", ""))
    # Lane cadence (defaults match the built-in lane; the server only forwards
    # explicit per-run overrides).
    parser.add_argument("--mid-term-s", type=float, default=MONITOR_DEFAULT_INTERVAL_S,
                        help="观察节奏（秒）：多久做一次观察；历史名 mid_term_s 保留")
    parser.add_argument("--interval-s", type=float, default=None,
                        help="观察节奏的新名字；与 --mid-term-s 同时给出时以它为准")
    # 观察窗口与节奏分开：--window-s 是"一次看多长的录像"，> 节奏即相邻观察重叠。
    parser.add_argument("--window-s", type=float, default=MONITOR_DEFAULT_WINDOW_S,
                        help="观察窗口（秒）：一次观察看多长的录像（可大于节奏=重叠）")
    parser.add_argument("--layout", default=MONITOR_DEFAULT_LAYOUT,
                        choices=list(monitor_frames.MONITOR_LAYOUTS),
                        help="画面布局：grid=前视时间网格+三视角细节图；panels=全三视角拼图")
    parser.add_argument("--details", type=int, default=monitor_frames.MAX_DETAIL_PANELS,
                        help="三视角细节图张数（0=只要时间网格）")
    parser.add_argument("--mid-frames", type=int, default=10,
                        help="历史参数：旧链路按帧数裁剪，现按 --window-s 换算")
    parser.add_argument("--long-term-midterms", type=int, default=3)
    # Lane switches (contract §4.1): the server skips spawning this process entirely
    # when the mid lane is off; --no-long-lane keeps mid summaries running without
    # long-term compression.
    parser.add_argument("--long-lane", action=argparse.BooleanOptionalAction, default=True)
    # K3 wiring — Monitor 思考自成一体（2026-10 解耦）：env 链换 VLM_MONITOR_*，
    # 不再读判定侧 VLM_WATCHER_*（api key 保留 VLM_WATCHER_API_KEY 兼容兜底，
    # 部署可共用一把钥匙而不共用端点/模型/思考开关）。
    parser.add_argument("--vlm-base-url",
                        default=os.environ.get("VLM_MONITOR_BASE_URL",
                                               os.environ.get("CEREBELLUM_VLM_BASE_URL", "")))
    parser.add_argument("--vlm-model", default=os.environ.get("VLM_MONITOR_MODEL", ""))
    parser.add_argument("--vlm-api-key",
                        default=os.environ.get("VLM_MONITOR_API_KEY")
                        or os.environ.get("VLM_WATCHER_API_KEY")   # 兼容兜底
                        or os.environ.get("CEREBELLUM_VLM_API_KEY")
                        or "")
    parser.add_argument("--thinking", action=argparse.BooleanOptionalAction,
                        default=_env_flag("VLM_MONITOR_THINKING", False))
    parser.add_argument("--thinking-mid", action=argparse.BooleanOptionalAction,
                        default=_env_flag("VLM_MONITOR_THINKING_MID", None))
    parser.add_argument("--thinking-long", action=argparse.BooleanOptionalAction,
                        default=_env_flag("VLM_MONITOR_THINKING_LONG", None))
    # Contract §2 mail plumbing — informational `progress` mails only; this
    # process never sends task_result and never writes the result marker.
    parser.add_argument("--mail-outbox", default=os.environ.get(
        "CEREBELLUM_MAIL_OUTBOX", "/tmp/cerebellum_mail.jsonl"))
    parser.add_argument("--brain-url", default="")
    parser.add_argument("--brain-id", default="brain")
    parser.add_argument("--instance-id", default=os.environ.get("CEREBELLUM_INSTANCE_ID", "default"))
    parser.add_argument("--task-id", default="")
    parser.add_argument("--watcher-scheme", default="")
    parser.add_argument("--group-id", default="")
    # ---- Monitor（2026-09 监视方案）：身份/抄送/等级/监视规则 ----
    parser.add_argument("--watch-rules", default=os.environ.get("XR_MONITOR_RULES", ""),
                        help="监视规则文本（一行一条）；命中合并一封 monitor_alert 重要邮件")
    parser.add_argument("--report-level", type=int, default=MONITOR_DEFAULT_REPORT_LEVEL,
                        help="阶段汇报邮件等级（1 唤醒 / 2 留意 / 3 常态）")
    parser.add_argument("--alert-level", type=int, default=MONITOR_DEFAULT_ALERT_LEVEL,
                        help="监视规则命中邮件等级")
    parser.add_argument("--alert-cooldown-s", type=float,
                        default=MONITOR_DEFAULT_ALERT_COOLDOWN_S,
                        help="同一规则的告警冷却窗（秒），窗内重复命中不再发")
    parser.add_argument("--from-name", default="", help="发件人昵称（展示用）")
    parser.add_argument("--from-addr", default="", help="发件人邮件通讯地址（本机收件口 URL）")
    parser.add_argument("--to-name", default="", help="收件人昵称（展示用，缺省 brain_id）")
    parser.add_argument("--cc-self-inbox", default="",
                        help="抄送自留信箱文件（给则每封邮件抄送自己；watcher 依此读上下文）")
    parser.add_argument("--self-addr", default="",
                        help="本机邮件地址——抄送列表里等于它（或 self）的条目落自留信箱")
    # 长期记忆桥（§分层模型）：server 下发的 scope=root task_id 共享文件；两个
    # 参数双给才启用，缺省 = 旧的进程内长记忆（兼容旧部署/独立运行）。
    parser.add_argument("--long-memory-scope", default="")
    parser.add_argument("--long-memory-dir", default="")
    # 叙述连续性（Monitor）：把上一段的叙述带进下一段。缺省关 = 每段独立。
    parser.add_argument("--history-continuity", action=argparse.BooleanOptionalAction,
                        default=_env_flag("XR_MONITOR_HISTORY_CONTINUITY", False),
                        help="叙述接续上一段（不重复讲、跨窗口状态对得上）")
    # 本体感受事实（机械测量）随叙述下发。缺省开；无状态遥测的部署自动退化。
    parser.add_argument("--state-facts", action=argparse.BooleanOptionalAction,
                        default=_env_flag("XR_MONITOR_STATE_FACTS", True),
                        help="把采集到的夹爪开合/关节运动作为已测事实随叙述下发")
    return parser


def _capture_loop(buffer, lock, address, stop_file, with_state=False):
    while not stop_file.exists():
        try:
            snap = grab_snapshot(address, with_state=with_state)
            with lock:
                buffer.append(snap)
        except Exception as exc:
            log({"phase": "capture_error", "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
        time.sleep(1.0)


def main() -> None:
    # Contract §2.3: tolerate unknown args (old server <-> new runner both ways).
    args, unknown = _parser().parse_known_args()
    if unknown:
        log({"phase": "memory_args_ignored", "unknown": unknown})
    if not args.vlm_base_url:
        raise SystemExit("--vlm-base-url required (or VLM_MONITOR_BASE_URL / CEREBELLUM_VLM_BASE_URL)")
    # 出厂不内置任何默认端点（旧 kimi-k3 默认已移除）：Monitor 与判定解耦后
    # 同样必须显式配置模型（VLM_MONITOR_MODEL，不读 VLM_WATCHER_MODEL）。
    if not str(args.vlm_model or "").strip():
        raise SystemExit("--vlm-model required (or VLM_MONITOR_MODEL); no built-in default shipped")
    buffer: deque = deque(maxlen=30)
    buf_lock = threading.Lock()
    stop_file = Path(args.stop_file)
    log({"phase": "memory_start", "instruction": args.instruction,
         "task_id": args.task_id or None, "watcher_scheme": args.watcher_scheme or None,
         "group_id": args.group_id or None, "model": args.vlm_model,
         "mid_term_s": args.mid_term_s, "window_s": args.window_s,
         "layout": args.layout, "details": args.details,
         "long_term_midterms": args.long_term_midterms})
    capture = threading.Thread(
        target=_capture_loop,
        args=(buffer, buf_lock, args.robot_address, stop_file, args.state_facts),
        name="memory-capture", daemon=True)
    capture.start()

    def snapshots(n):
        with buf_lock:
            return list(buffer)[-n:]

    def thinking(lane):
        flag = {"mid": args.thinking_mid, "long": args.thinking_long}[lane]
        return args.thinking if flag is None else flag

    # 长期记忆桥：scope+dir 双给才挂到共享文件（server 已校验 scope 并已 touch
    # 桥文件；makedirs 只为人肉拉起时的兜底）。
    long_memory_file = long_meta_file = None
    if args.long_memory_scope and args.long_memory_dir:
        os.makedirs(args.long_memory_dir, exist_ok=True)
        long_memory_file = Path(args.long_memory_dir) / f"{args.long_memory_scope}.txt"
        long_meta_file = Path(args.long_memory_dir) / f"{args.long_memory_scope}.meta.json"

    # Monitor 抄送自留：给了自留信箱就把「自己」放进 cc（地址用 self 哨兵
    # 或实例真实地址）——Mailer 负责把该条目落文件，watcher 按最新邮件读
    # 上下文。收发四件套（昵称/地址/抄送/等级）从此在信封全程可见。
    cc = []
    if args.cc_self_inbox:
        cc.append({"name": f"{args.from_name or '小脑监视'}·自留",
                   "address": args.self_addr.strip() or Mailer.SELF_ADDRESS})
    log({"phase": "monitor_identity", "from_name": args.from_name or None,
         "from_addr": args.from_addr or None, "to_name": args.to_name or None,
         "cc_self": bool(cc), "rules": len(parse_watch_rules(args.watch_rules)),
         "report_level": args.report_level, "alert_level": args.alert_level})
    lane = MemoryLane(
        instruction=args.instruction,
        output_locale=args.output_locale,
        mid_term_s=args.mid_term_s, mid_frames=args.mid_frames,
        interval_s=args.interval_s, window_s=args.window_s,
        layout=args.layout, details=args.details,
        # --no-long-lane: 0 disables compression while mid summaries continue.
        long_term_midterms=args.long_term_midterms if args.long_lane else 0,
        vlm_base_url=args.vlm_base_url, vlm_model=args.vlm_model,
        vlm_api_key=args.vlm_api_key, thinking=thinking,
        robot_address=args.robot_address, stop_file=args.stop_file,
        pause_file=args.pause_file, frame_provider=snapshots,
        mailer=Mailer(args.mail_outbox, args.brain_url,
                      self_inbox=args.cc_self_inbox or None,
                      self_addr=args.self_addr or None),
        task_id=args.task_id, brain_id=args.brain_id,
        instance_id=args.instance_id,
        long_memory_file=long_memory_file, long_meta_file=long_meta_file,
        watch_rules=parse_watch_rules(args.watch_rules),
        history_continuity=args.history_continuity,
        state_facts=args.state_facts,
        report_level=args.report_level, alert_level=args.alert_level,
        alert_cooldown_s=args.alert_cooldown_s,
        from_name=args.from_name, from_addr=args.from_addr,
        to_name=args.to_name or args.brain_id, cc=cc,
    )
    lane.run()
    log({"phase": "memory_exit", "task_id": args.task_id or None})


if __name__ == "__main__":
    main()
