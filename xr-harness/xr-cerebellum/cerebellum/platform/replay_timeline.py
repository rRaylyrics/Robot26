"""回放时间线各轨道纯构建器（零 IO；构建侧从 recordings._recording_timeline 拆出）。

数据源（文件读取全在 recordings._recording_timeline，本模块只收「解析好的事件
列表/锚点」——路径必须在调用时经模块级常量解析，纯函数化便于单测护航）：
- run 目录（权威）：run.json（started_at/ended_at/duration_s/instruction/
  instructions/task/detail/run_mode/execution_scheme）、watcher.log（判定头
  stdout 的 JSONL）、takeover.jsonl（接管审计事件流）、vla.log（运动环 stdout
  的 JSONL）、monitor_inbox.jsonl（Monitor 抄送自己的自留信箱，F12）。
- 录制包（补充）：manifest.json（videos 原样）、state.json（samples →
  video_t0_ms/samples 数）、mail.jsonl（**全局 outbox 的字节切片**，必须按
  task_id 字段过滤——切片里混着同机其它 run 的邮件）、monitor_inbox.jsonl
  （run 自留信箱的随包副本，脱离 run 目录的机器上 Mails 轨道仍可读）。

各轨道与「为什么」：
1. instructions（指令切分）：多步 run 的逐步文本与边界，步 id = index+1（plan
   的步号从 1 起）。第 1 步恒从 run 起点开始——指令先于动作：run 一开局
   指令就挂起，首拍的采集/推理就是「在执行这条指令」（旧实现把步 1 挂在
   首条判定派发时刻，判定节拍 ~3s，界面上的指令块凭空缺一截）。第 2 步起
   的边界三级来源——首条 step==k 的 watcher_judge 派发时刻（最准：判定头
   在步推进后立刻对新步开判）→ task_step 邮件
   （completed_step==k-1 的 ts_unix_ms ≈ 第 k-1 步确认完成的时刻，即第 k 步
   起点）→ task_result.steps 台账（started + 逐步 elapsed_s 累加；终局邮件才
   寄出，是兜底的兜底）。完全没有边界信息的后续步（= run 结束都没推进到那
   里）：start=end=呈现终点（带视频的包 = 视频尾）的诚实零宽（前端给最小宽
   度），**最后一个有真实边界的步**吃掉剩余时间轴——旧规则让从未执行的
   最后一步吞掉整段尾巴、把正在执行的步压成零宽，完全是错的
   （事故 run-3daef1b74e32：步 3 跑长纠偏，界面上却只见「5.」顶天立地）。
2. actions（执行方案分段）：模型段 = vla.log 逐拍真实执行窗口，**cycle
   分块呈现**——每拍一块 [elapsed−exec, elapsed]（exec=motion_ms，被抢占
   拍退 cycle_ms−capture−infer），拍间推理间隔如实留缝（UI 反馈：整段
   一条「模型执行」与真实时间对不上）。人工段不切分：遥操动作完全连续、
   无拍结构，会话区间即一整个块。窗口与 wall clock 的
   锚定：elapsed_s 相对运动环起点（≈ run.started_at，实测偏差 <0.3s——
   cycle1 窗口起点 0.26s 对得上首帧画面运动的 0.19s 像素审计）。
   RTC continuous 连续带保留逐拍来源（timing_counts/rtc_chunks）：实测拍与
   被 stop 中断的推算末拍混合时带级 timing=mixed，绝不因一拍推算把整段抹成
   estimated；不同物理 RTC session（stop→restart）永不拼成一条带。
   takeover.jsonl 按 session_id 聚合成人工段 [requested, 终局]，逐拍窗口被
   人工段裁剪（接管期间运动环停摆通常无 cycle 行，裁剪只是防御）。接管回滚
   分叉 = takeover_replay_confirmed.cursor_index（操作员确认的回放游标，模型
   从该点重演）——F8 起回放会话切成两段（回放调整 = 受理→遥操投入的 scrub
   与交接悬停，非人工数据；人工 = 遥操投入起），被放弃侧枝的点级数据本就
   随包（trajectory.jsonl 的 branch_point 档），运动波形按 src=branch 虚线
   呈现；高频 takeover_replay_axis 行（~100ms/条）聚合成 direction 变化序列
   + 总条数 scrub_samples + 确认前最后一条的 cursor_total。
   F5 起：会话起点优先 requested_at_unix_ms、终点优先 teleop_stopped_at_unix_ms
   （实体键按压另有 pressed_at_unix_ms）；takeover_trajectory.jsonl 的
   state_sample 点级数据按会话归位进 action.samples（≤240 点抽样降密，
   sample_total 记全量），人工段从「只有区间+路径统计」升级为逐点可对帧。
   voice 顶层轨（F5.3）：asr_markers 录音窗口段 + asr_used 识别文本点，
   与既有指令/接管提交点并排即可摊开「说话→识别→提交」滞后。
3. watchers（判定详情）：watcher.log 七个 phase 词表逐行收录（含 Batch 3 人工
   辅助统一后的 watcher_candidate——候选点击也进时间线，否则操作员动作从
   录制回放里消失）；guard_v4 头所有事件无时钟，整段落 run 起点是可接受退化。
   F4 后判定帧↔录制帧精确绑定（video_frame/video_binding/binding_skew_ms），
   guard_v4 终局行也带 triggered_ts_unix_ms/snap_ts。
4. mails（F12）：Monitor 方案的邮件化交互在回放侧的投影。一封邮件一个节点，
   位置 = 信封 ts_unix_ms（Mailer 盖章的发送时刻）；等级（level）与类别
   （event）二维编码，一封信的两个问题各自有答案——「这是什么邮件」与「该不该
   打扰大脑」。两源合一：outbox 切片（本机发出，主通道已 spool）与 run 自留
   信箱（本机作为被抄送方收到），按 message_id 归并投递事实而不重复成两点；
   完整信封原件随节点带给详情面板，按真实邮件形态展示。

时间戳兜底链（watcher 事件没有统一时钟，逐事件尽量还原「判定派发时刻」）：
triggered_ts_unix_ms（kimi/云判定头写入，int 毫秒）
→ ts_unix_ms（兼容假名：旧测试夹具/部分头写入）
→ 行首 ts（human_watcher 的 log() 前置 float 秒，×1000；>1e11 视作已是毫秒）
→ 同 seq 的 watcher_judge 反查（mistake/correction 系事件无时钟，但由同 seq
   的判定触发，借用该判定的派发时刻，误差在一次判定节拍内）
→ None（F4：不再落 started_ms——把「时刻未知的判定」钉在视频 0s 会误导
   复盘，前端单独成列呈现；guard_v4 事件现已自带时钟，走不到这一级）。
实现分两遍：先扫 watcher_judge 建 seq→派发时刻映射，再逐事件走链解析。
"""

from __future__ import annotations

import bisect
import json
import math
import re
from urllib.parse import urlsplit, urlunsplit

# watcher.log 里进时间线的 phase 词表：判定/候选点击/误判/停机/纠偏起-注-收
# 七类。词表外 phase（judge_shed、watcher_step_stale 等运维行）不进回放。
WATCHER_PHASES = frozenset({
    "watcher_judge", "watcher_candidate", "watcher_mistake", "watcher_stop",
    "watcher_correction_start", "watcher_correction_apply",
    "watcher_correction_done", "watcher_verdict_progress", "watcher_review_requested",
    "watcher_review_receipt", "watcher_plan_applied", "watcher_diagnostic",
})

# takeover.jsonl 里宣告人工段起点的事件（takeover_replay_entered 是开了回放
# 调整的变体入口，同样是会话起点）。
TAKEOVER_START_EVENTS = frozenset({
    "takeover_requested", "takeover_replay_entered",
})
# 宣告人工段终局的事件（与 server._takeover_audit_summary 的终局集合同款）。
TAKEOVER_TERMINAL_EVENTS = frozenset({
    "takeover_resumed_model", "takeover_cancelled", "takeover_run_ended",
    "takeover_failed",
})

# 终局事件 → 悬停摘要里的人类可读结局（detail 文本用，不影响 result 字段）。
_RESULT_LABELS = {
    "takeover_resumed_model": "恢复模型驱动",
    "takeover_cancelled": "取消接管",
    "takeover_run_ended": "run 结束时仍在人工接管",
    "takeover_failed": "接管失败",
}


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _float_or_none(value):
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def parse_jsonl(lines):
    """逐行 JSON 解析成 dict 列表（判定头/运动环 stdout 混有启动横幅与异常栈，
    非 JSON 行跳过、非 dict 行丢弃）。"""
    events = []
    for line in lines:
        try:
            value = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def _run_bounds(run_meta):
    """run.json 的 started_at/ended_at（秒 float）→ 毫秒锚点。

    ended 缺失回落 started（与拆分前 _recording_timeline 的旧行为逐字一致：
    未记 ended_at 的旧 run 不编造终点）。"""
    start = run_meta.get("started_at")
    end = run_meta.get("ended_at")
    start_ms = int(float(start) * 1000) if start else None
    end_ms = int(float(end) * 1000) if end else start_ms
    return start_ms, end_ms


# ---------------------------------------------------------------------------
# Watchers 轨道
# ---------------------------------------------------------------------------

def _seq_trigger_index(events):
    """第一遍扫描：watcher_judge 的 seq → 派发时刻（毫秒）。

    后续无时钟事件（mistake/correction 系）按 seq 反查这张表。同 seq 多条判定
    取首条——派发时刻单调递增，首条即该 seq 的原发时刻。"""
    index = {}
    for ev in events:
        if ev.get("phase") != "watcher_judge":
            continue
        seq = _int_or_none(ev.get("seq"))
        ts = _int_or_none(ev.get("triggered_ts_unix_ms"))
        if seq is None or ts is None or seq in index:
            continue
        index[seq] = ts
    return index


def resolve_watcher_ms(ev, seq_triggers, started_ms):
    """单事件的时间戳兜底链（模块头所述五级），返回毫秒或 None。

    F4 修订：完全无钟的事件不再落到 started_ms——把「时刻未知的判定」钉在
    视频 0s 会误导复盘；None 让前端单独成列呈现。"""
    ts = _int_or_none(ev.get("triggered_ts_unix_ms"))
    if ts is not None:
        return ts
    ts = _int_or_none(ev.get("ts_unix_ms"))
    if ts is not None:
        return ts
    raw = _float_or_none(ev.get("ts"))
    if raw is not None:
        # human_watcher 的 log() 前置 float 秒；>1e11 说明写入方给的就是毫秒。
        return int(round(raw * 1000.0)) if raw < 1e11 else int(raw)
    ts = seq_triggers.get(_int_or_none(ev.get("seq")))
    if ts is not None:
        return ts
    return None


def _sample_bind_ts(sample):
    """样本的绑定时刻（毫秒）：优先 front 相机头戳（物理帧钟），旧包没有该键
    时退目录时间戳（采样完成墙钟）——两档都可用，后者带 ~20-30ms 系统性滞后。"""
    ts = _int_or_none(sample.get("front_ts_unix_ms"))
    return ts if ts else _int_or_none(sample.get("timestamp_unix_ms"))


# nearest 档的偏差上限：超过即认定无对应帧（时钟域异常/跨 run 混档），
# 误配一帧比缺一帧更误导复盘。
_BIND_SKEW_LIMIT_MS = 1000


def _build_bind_index(samples):
    """watcher 帧绑定的预计算索引（对抗评审 perf 修复）。

    逐事件全量重建 stamped 列表 + 线性扫是 O(事件×样本)：10Hz×30min run
    ≈ 720 判定 × 18000 样本，timeline 接口单次请求要 5s+ CPU。改为进事件
    循环前一次构建——md5 → 首个命中索引（setdefault 保首匹配，与原逐条
    扫描的首中语义一致）、绑定时刻升序列表供事件侧 bisect 最近邻。
    O(N log N) 构建 + O(log N) 每事件。"""
    md5_index: dict = {}
    frame_index: dict = {}
    stamped = []
    for index, sample in enumerate(samples or []):
        if sample.get("front_frame_id"):
            frame_index.setdefault(sample["front_frame_id"],index)
        md5 = sample.get("front_md5")
        if md5:
            md5_index.setdefault(md5, index)
        # 时间对齐原则：头戳被读取时刻顶替过（fallback）的样本不进绑定
        # 索引——它的 ts 不是 t_frame，拿它做最近邻会把「读取时刻」当
        # 「帧时刻」传播给判定绑定。WHEP 帧的 whep_abs_capture_time 是真时刻
        # （MediaMTX 从相机 header 推出的绝对 UTC），与 header 同权。
        if (sample.get("front_ts_source") or "header") in (
                "header", "whep_abs_capture_time"):
            ts = _sample_bind_ts(sample)
            if ts is not None:
                stamped.append((ts, index))
    stamped.sort()
    return {"md5": md5_index, "frame_id": frame_index, "stamped": stamped,
            "ts": [ts for ts, _ in stamped]}


def _nearest_bind_skew(bind_index, ts_ms):
    """ts_ms（毫秒）到录制样本绑定时刻的最近距离；无绑定材料 → None。"""
    if not bind_index or ts_ms is None:
        return None
    stamped = bind_index.get("stamped") or []
    if not stamped:
        return None
    pos = bisect.bisect_left(bind_index["ts"], ts_ms)
    candidates = []
    if pos > 0:
        candidates.append(stamped[pos - 1][0])
    if pos < len(stamped):
        candidates.append(stamped[pos][0])
    if not candidates:
        return None
    skew = min(abs(value - ts_ms) for value in candidates)
    return skew if skew <= _BIND_SKEW_LIMIT_MS else None


def _bind_judge_snapshot(samples, snap_ts_ms, snap_md5, bind_index=None, snap_frame_id=None):
    """F4（replay-alignment-audit.md）：判定帧 ↔ 录制样本帧的两级绑定。

    第一档「同一物理帧」：md5 命中（watcher 与 ReplayStore 拿到的是同一个
    hub 缓存帧的同一份压缩字节，base64 再编码逐字节相同）或 front 头戳相等
    ——真实包实测 10 条判定 2 条精确命中。
    第二档 nearest：头戳最近邻（快照落在两拍之间，实测 8/10、偏差 ≤110ms
    @5Hz），记录偏差量供前端展示「差多少」。
    bind_index 传入 build_watcher_track 预计算的 _build_bind_index 结果
    （缺省 None 时内部现算，纯函数语义不变，旧调用/测试零改动）。
    返回 (sample_index | None, binding, skew_ms)；binding ∈
    {"md5","exact_ts","nearest","none"}。"""
    if not samples:
        return None, "none", None
    index_data = bind_index if bind_index is not None else _build_bind_index(samples)
    # Shared epoch:sequence is authoritative even when JPEGs were re-encoded.
    # Keep the existing wire binding enum: equal identity must also have the
    # same source timestamp; otherwise report missing instead of guessing.
    import re
    if snap_frame_id and re.fullmatch(r'[0-9a-f]{32}:[0-9]+',str(snap_frame_id)):
        index=index_data.get('frame_id',{}).get(snap_frame_id)
        if index is not None and _sample_bind_ts(samples[index])==snap_ts_ms:
            return index,'exact_ts',0
        return None,'none',None
    if snap_md5:
        index = index_data["md5"].get(snap_md5)
        if index is not None:
            return index, "md5", 0
    if snap_ts_ms is not None:
        stamped = index_data["stamped"]
        if stamped:
            # bisect 最近邻：插入点左侧与右侧候选取 |Δ| 最小（并列取时刻
            # 较早者——样本时刻升序与索引序通常一致，与原线性扫的首中
            # 语义对齐）。仅比较两个邻位即够：更远的候选 |Δ| 只会更大。
            pos = bisect.bisect_left(index_data["ts"], snap_ts_ms)
            candidates = []
            if pos > 0:
                candidates.append(stamped[pos - 1])
            if pos < len(stamped):
                candidates.append(stamped[pos])
            best_ts, best_index = min(
                candidates,
                key=lambda pair: (abs(pair[0] - snap_ts_ms), pair[1]))
            skew = abs(best_ts - snap_ts_ms)
            if skew == 0:
                return best_index, "exact_ts", 0
            if skew <= _BIND_SKEW_LIMIT_MS:
                return best_index, "nearest", skew
    return None, "none", None


def _seq_fingerprint_index(events):
    """第一遍顺带扫描：watcher_judge 的 seq → 判定材料（快照指纹 + 判定目标）。

    stop/mistake/candidate 行更新的日志自带这些字段，但历史日志经常只有
    judge 行带（事故对照：历史中 watcher_stop 行裸奔）——同 seq 的行指向
    同一次判定、看的是同一帧、问的是同一句指令，构建侧反查继承，历史包也
    能完成帧绑定与「当时判定什么」的回放。三项全空的行不登记；同 seq 以
    先见者为准。"""
    out = {}
    for ev in events or []:
        if ev.get("phase") != "watcher_judge":
            continue
        seq = _int_or_none(ev.get("seq"))
        if seq is None or seq in out:
            continue
        entry = {
            "judge_id": ev.get("judge_id") or None,
            "snap_ts": _float_or_none(ev.get("snap_ts")),
            "snap_md5": ev.get("snap_md5") or None,
            "snap_frame_id": ev.get("snap_frame_id") or None,
            "instruction": ev.get("instruction") or None,
        }
        # INITIAL/PREVIOUS 参考帧指纹：两前缀同形采集，键序随行固定（构建侧
        # _bind_role_frame 按同一前缀反查继承）。
        for prefix in ("initial", "prev"):
            entry[prefix + "_ts"] = _float_or_none(ev.get(prefix + "_ts"))
            entry[prefix + "_md5"] = ev.get(prefix + "_md5") or None
            entry[prefix + "_frame_id"] = ev.get(prefix + "_frame_id") or None
        if all(value is None for value in entry.values()):
            continue
        out[seq] = entry
    return out


def _video_slot(ts_ms, anchor):
    """时刻(毫秒) → 视频帧号：**老包（槽摆位）**的公式（slot =
    round((ts − t0) × fps / 1000)），越界时刻（判定早于视频起点/晚于
    画面最后能播到的一帧）→ None。

    anchor = (t0_ms, fps, frame_count[, index_placement[, skip_ctx]])。
    mp4 里帧号与时刻是构造性恒等——「绑定到视频帧号、点击查看时直接取」
    在这里就是纯算术，不需要再存一份像素（包内样本 JPEG 已被同帧内容编码
    成的 mp4 去重顶替）。序号摆位的新包不该走这里：手上有样本序号时用
    _bind_video_frame。skip_ctx（剪集包，record_skip 启用剪出空窗口后）=
    {"ranges": [...], "frame_of": [...]}：剪掉的墙钟跨度在视频里零宽，时刻
    先过 _compress_video_ms 再进公式；落在剪集内 → 压到该段左缘的切点帧。"""
    if anchor is None or ts_ms is None:
        return None
    t0_ms, fps, frame_count = anchor[:3]
    if t0_ms is None or not fps or fps <= 0 or not frame_count or frame_count <= 0:
        return None
    skip = anchor[4] if len(anchor) > 4 else None
    if isinstance(skip, dict) and skip.get("ranges"):
        video_ms = _compress_video_ms(ts_ms, t0_ms, skip["ranges"])
    else:
        video_ms = ts_ms - t0_ms
    slot = int(round(video_ms * fps / 1000.0))
    if slot < 0 or slot >= frame_count:
        return None
    return slot


def _bind_video_frame(index, ts_ms, anchor):
    """样本序号 → 视频帧号：序号摆位包（帧 i ≡ 样本 i）直接用序号本身。

    判定帧绑定（F4）要的是「点开看的就是模型当时看的那一帧」。槽公式在相机
    头戳游走时是近似的（实测 49s 的 run 里相位可差 ±0.37s ≈ 十几帧）；新包
    的帧就是按样本序号摆的，序号即帧号，一位不差。老包（无 placement 键）
    的帧确实是按槽铺的，回落槽公式——两条路各自与自己的编码侧对齐。"""
    if anchor is None:
        return None
    if index is not None and len(anchor) > 3 and anchor[3]:
        frame_count = anchor[2] or 0
        skip = anchor[4] if len(anchor) > 4 else None
        frame_of = skip.get("frame_of") if isinstance(skip, dict) else None
        index = int(index)
        if isinstance(frame_of, list):
            # 剪集包：帧号 = 序号 − 前面被剪样本数（被剪样本 None——诚实
            # 「视频里没这帧」，前端隐藏取帧入口，不拿相邻帧冒充）。
            if 0 <= index < len(frame_of):
                return frame_of[index]
            return None
        return index if 0 <= index < frame_count else None
    return _video_slot(ts_ms, anchor)


def _bind_role_frame(ev, prefix, inherited, samples, video_anchor, bind_index):
    """INITIAL/PREVIOUS 参考帧绑定（两前缀共用一份骨架）：与主帧同套指纹档位。

    读 <prefix>_ts/<prefix>_md5 → 同 seq judge 行继承（只补空、不覆盖行自带
    值）→ _bind_judge_snapshot（md5 → 采集戳最近邻阈值 → none）→ 视频帧号
    换算。返回 (ts_unix_ms, video_frame, binding, skew_ms)，按序进
    <prefix>_ts_unix_ms / <prefix>_video_frame / <prefix>_video_binding /
    <prefix>_binding_skew_ms 四键。无指纹（首判/老日志）→ 绑定三键全 None；
    wire 戳按 is-not-None 口径（ts=0 这种边界也如实带 0），绑定侧沿用
    falsy 口径（ts=0 不当采集戳用）——两口径之差是随行的原样语义。"""
    ts = _float_or_none(ev.get(prefix + "_ts"))
    md5 = ev.get(prefix + "_md5") or None
    frame_id = ev.get(prefix + "_frame_id") or None
    if inherited:
        if ts is None:
            ts = inherited.get(prefix + "_ts")
        if md5 is None:
            md5 = inherited.get(prefix + "_md5")
        if frame_id is None:
            frame_id = inherited.get(prefix + "_frame_id")
    ts_ms = int(round(ts * 1000.0)) if ts is not None else None
    if ts is None and not md5:
        return ts_ms, None, None, None
    bind_ts_ms = int(round(ts * 1000.0)) if ts else None
    index, binding, skew_ms = _bind_judge_snapshot(
        samples, bind_ts_ms, md5, bind_index, frame_id)
    frame = None
    if index is not None:
        if video_anchor is not None:
            frame = _bind_video_frame(
                index, _int_or_none(samples[index].get("timestamp_unix_ms")),
                video_anchor)
        else:
            frame = index
    return ts_ms, frame, binding, skew_ms


def build_watcher_track(events, started_ms, samples=None, judge_frame_seqs=None,
                        video_anchor=None):
    """watcher.log 事件列表 → watchers 轨道（契约键全量，缺失置 null）。

    at_ms/state/phase/reason/instruction 五键与拆分前的旧行为逐字一致（前端
    已消费）；其余键为 v2 加性透传。按 at_ms 升序（稳定排序：同时刻保序，
    时刻未知的事件排最后）。samples 传入时执行 F4 判定帧↔录制帧绑定。
    judge_frame_seqs = 判定帧落盘目录（<run>/judge_frames/）里真实存在的
    seq 集合：给出时，凡是 seq 在集合内的判定相关相位（judge/stop/candidate/
    mistake/纠偏系）都挂 judge_frame 文件名基干（这些相位引用同一次判定，
    看的正是 seqNNNN 那三张图）；缺省 None = 旧行为（仅 watcher_judge 挂）。
    video_anchor = (t0_ms, fps, frame_count)——给出时绑定的 video_frame 一律
    换算成 mp4 帧号（与编码摆位同一公式，像素单源、点击直接取）；缺省退
    样本序号（无视频锚点的老包）。时间兜底档（binding="time"）只在有视频
    锚点时启用：无快照指纹的判定行也按判定时刻指到当时的视频帧。"""
    seq_triggers = _seq_trigger_index(events or [])
    seq_fingerprints = _seq_fingerprint_index(events or [])
    # 预计算绑定索引一次，供下方逐事件复用（perf：见 _build_bind_index）。
    bind_index = _build_bind_index(samples) if samples else None
    items = []
    for history_id, ev in enumerate(events or []):
        phase = ev.get("phase")
        if phase not in WATCHER_PHASES:
            continue
        seq = _int_or_none(ev.get("seq"))
        # judge_frame：判定帧回看面（/runs/<task>/judge_frames/）的文件名基干。
        # 给出落盘 seq 集合时按集合认（真正的判定帧覆盖 stop/candidate/mistake
        # 等所有同判定的行）；否则退回旧规则（仅 watcher_judge 行按 seq 命名）。
        frame = None
        if judge_frame_seqs is not None:
            if seq is not None and seq in judge_frame_seqs:
                frame = f"seq{seq:04d}"
        elif phase == "watcher_judge" and seq is not None and seq >= 0:
            frame = f"seq{seq:04d}"
        output = ev.get("output")
        enforced = ev.get("enforced")
        resolved = ev.get("resolved")
        # F4：判定帧绑定（snap_ts 秒 float → 毫秒；watcher_stop/guard 事件
        # 也可能带指纹）。at_ms 仍是事件时刻（triggered 优先）——「何时判定」
        # 与「看的是哪一帧」是两件事，帧级定位由 video_frame 承载。
        # 行里缺指纹时按 seq 从同判定的 watcher_judge 行继承（历史日志只有
        # judge 行带指纹）——继承只补空，不覆盖行自带值。
        snap_ts_raw = _float_or_none(ev.get("snap_ts", ev.get("observed_at")))
        snap_md5 = ev.get("snap_md5") or None
        snap_frame_id = ev.get("snap_frame_id") or None
        inherited = seq_fingerprints.get(seq) if seq is not None else None
        judge_id = ev.get("judge_id") or (inherited.get("judge_id") if inherited else None)
        instruction = ev.get("instruction")
        if inherited:
            if snap_ts_raw is None:
                snap_ts_raw = inherited["snap_ts"]
            if snap_md5 is None:
                snap_md5 = inherited["snap_md5"]
            if snap_frame_id is None:
                snap_frame_id = inherited.get("snap_frame_id")
            if not instruction:
                # 判定目标同判：stop/mistake/candidate 老行不带 instruction 时
                # 反查同 seq judge 行（看的是同一句话）。
                instruction = inherited["instruction"]
        snap_ts_ms = int(round(snap_ts_raw * 1000.0)) if snap_ts_raw else None
        at_ms = resolve_watcher_ms(ev, seq_triggers, started_ms)
        sample_frame, binding, skew_ms = _bind_judge_snapshot(
            samples, snap_ts_ms, snap_md5, bind_index, snap_frame_id)
        video_frame = None
        if sample_frame is not None:
            if video_anchor is not None:
                # 帧号换算与编码侧同一契约：序号摆位包（新）用样本序号本身，
                # 槽摆位包（老）用样本目录墙钟走槽公式。越界 → 视频里没这帧。
                dir_ts = _int_or_none(
                    samples[sample_frame].get("timestamp_unix_ms"))
                video_frame = _bind_video_frame(
                    sample_frame, dir_ts, video_anchor)
            else:
                # 无视频锚点的老包：video_frame 沿用旧语义（样本序号，
                # frame_samples 下标——老包帧级视图仍靠包内 JPEG 取图）。
                video_frame = sample_frame
        # INITIAL 参考帧绑定（runs 带 --judge-initial-frame 时存在）：与主帧
        # 同套指纹档位（md5 → 采集戳阈值 → none）。「当时喂给模型的 INITIAL
        # 参考帧」也能直接点开看——视频帧号同样不另存像素。
        (initial_ts_unix_ms, initial_frame, initial_binding,
         initial_skew_ms) = _bind_role_frame(
             ev, "initial", inherited, samples, video_anchor, bind_index)
        # PREVIOUS 上一判定帧绑定（2026-09-19 起判定事件带 prev_ts/prev_md5；首判
        # 与老日志为空→绑定键随行但全 None）：与主帧/INITIAL 同套指纹档位。
        (prev_ts_unix_ms, prev_frame, prev_binding,
         prev_skew_ms) = _bind_role_frame(
             ev, "prev", inherited, samples, video_anchor, bind_index)
        if (binding == "none" and video_anchor is not None
                and at_ms is not None):
            # 全判定有帧：兜底档「按判定时刻取当时视频帧」——无快照指纹的行
            # （旧日志缩印、人工判定、guard 事件）也指得到画面。
            # 时间对齐原则修订：skew 报「事件时刻与最近录制样本 t_frame 的
            # 真实距离」（此前只报槽位量化差 ≤17ms，谎称对齐良好）；无绑定
            # 材料可量时 skew=None（前端显示未知而非伪精度）。
            slot = _video_slot(at_ms, video_anchor)
            if slot is not None:
                video_frame = slot
                binding = "time"
                skew_ms = _nearest_bind_skew(bind_index, at_ms)
        item = {
            "at_ms": at_ms,
            # mistake 行多数无 state 字段——保留旧行为回填 "mistake"。
            "state": ev.get("state") or ("mistake" if phase == "watcher_mistake" else None),
            # 判定者标签（加性 wire）：model / human_assist / human；老日志无
            # 此键 → null（前端按模型圆点渲染，天然向后兼容）。
            "judge": ev.get("judge") or ev.get("source") or None,
            # Stable cross-recording locator for this watcher judgment.
            # 底稿溯源（加性 wire）：接管等效判定的事件带 takeover——前端标
            # 「接管触发」，与真人按键的判定记录可分辨；老日志无此键 → null。
            "triggered_by": ev.get("triggered_by") or None,
            # 失败转接管底稿（verdict_mixin watcher_stop takeover=True）：确认
            # error 未停机、已按接管设定请求人工接管——与 live 事件流的
            # 「转接管」同一字段；老日志无此键 → None（前端按普通终局画）。
            "takeover": (True if ev.get("takeover") is True else None),
            # Human reason-dialog provenance: the event is positioned at the
            # original trigger even when the dialog was confirmed/cancelled
            # later.  A cancelled pending judgment is explicitly a false
            # positive, with its cancel wall-clock retained for audit.
            "false_positive": (ev.get("false_positive")
                                if isinstance(ev.get("false_positive"), bool)
                                else None),
            "cancelled_action": ev.get("cancelled_action") or None,
            "cancelled_at_unix_ms": _int_or_none(ev.get("cancelled_at_unix_ms")),
            "confirmed_at_unix_ms": _int_or_none(ev.get("confirmed_at_unix_ms")),
            "phase": phase,
            "reason": ev.get("reason") or ev.get("mistake_reason"),
            "instruction": instruction,
            "seq": seq,
            "step": _int_or_none(ev.get("step", ev.get("step_id"))),
            "episode": _int_or_none(ev.get("episode")),
            "depth": _int_or_none(ev.get("depth")),
            "count": _int_or_none(ev.get("count")),
            "need": _int_or_none(ev.get("need")),
            "enforced": enforced if isinstance(enforced, bool) else None,
            "note": ev.get("note") or None,
            "resolved": resolved if isinstance(resolved, bool) else None,
            "infer_s": _float_or_none(ev.get("infer_s")),
            "finish": ev.get("finish") or None,
            # 解析后值（含同 seq judge 行继承）——快照墙钟与绑定用的是同一份。
            "snap_md5": snap_md5,
            "snap_ts_unix_ms": snap_ts_ms,
            # 时间对齐原则：snap_ts 的来源随行（header/fallback/None=老日志
            # 未带）——绑定可信度与「读取时刻冒充帧时刻」可分辨。
            "snap_ts_source": ev.get("snap_ts_source") or None,
            "video_frame": video_frame,
            "video_binding": binding,
            "binding_skew_ms": skew_ms,
            # INITIAL 参考帧（任务起点对照图，真发给模型才非空）：采集戳/绑定
            # 档/视频帧号——详情点开即见「当时喂给模型的 INITIAL 参考帧」。
            "initial_ts_unix_ms": initial_ts_unix_ms,
            "initial_video_frame": initial_frame,
            "initial_video_binding": initial_binding,
            "initial_binding_skew_ms": initial_skew_ms,
            # PREVIOUS 上一判定帧（2026-09-19 起；首判/老日志为空）：详情点开
            # 即见「当时喂给模型的 PREVIOUS 帧」，与 INITIAL 同一绑定口径。
            "prev_ts_unix_ms": prev_ts_unix_ms,
            "prev_video_frame": prev_frame,
            "prev_video_binding": prev_binding,
            "prev_binding_skew_ms": prev_skew_ms,
            # watcher.py 扩展后的结构化 VLM 输出（加性 wire），有则透传。
            "output": output if isinstance(output, dict) else None,
            "judge_frame": frame,
            # 判定帧自己的三视角配对（加性 wire，2026-09）：watcher 早就把
            # snap_left/right_ts_unix_ms 写进日志（judge_one_mixin /
            # judge_rules_mixin / verdict_mixin），但**没有任何消费者**——
            # 「这次判定看到的左右腕是不是旧帧」在回看里无从判断。这里随行
            # 下发：pair_skew_ms = max(|left−front|, |right−front|)，与录制
            # 样本的配对口径同源（都是 hub 缓存帧的头戳）。老日志缺键 → null。
            "snap_left_ts_unix_ms": _int_or_none(
                ev.get("snap_left_ts_unix_ms")) or None,
            "snap_right_ts_unix_ms": _int_or_none(
                ev.get("snap_right_ts_unix_ms")) or None,
            "pair_skew_ms": _pair_skew_ms(
                snap_ts_ms,
                _int_or_none(ev.get("snap_left_ts_unix_ms")),
                _int_or_none(ev.get("snap_right_ts_unix_ms"))),
        }
        # Additive field: omit it for legacy events so old consumers/tests that
        # compare the exact v1 shape remain compatible.
        if judge_id:
            item["judge_id"] = judge_id
        if ev.get("source") in {"reward", "execution_monitor", "agent_monitor"} or phase == "watcher_plan_applied":
            item["history_id"] = history_id
        items.append(item)
    items.sort(key=lambda item: (
        item.get("at_ms") is None, item.get("at_ms") or 0))
    return items


def _pair_skew_ms(front_ms, left_ms, right_ms):
    """三视角配对偏差（毫秒）= max(|left−front|, |right−front|)。

    与录制样本的配对口径同源：三路都是同一个 camera hub 缓存帧的头戳，
    front 是枢轴（ReplayStore 按 front 帧沿建样本）。任一路缺头戳 → None
    （宁缺勿假：算不出偏差就不报 0，0 会被读成「完美对齐」）。"""
    if not front_ms:
        return None
    deltas = []
    for stamp in (left_ms, right_ms):
        if stamp:
            deltas.append(abs(int(stamp) - int(front_ms)))
    return max(deltas) if deltas else None


def build_takeover_marks(takeover_events, watchers, started_ms, ended_ms,
                         video_anchor=None):
    """接管会话 → watcher 轨道的「接管点」：没输接管理由、没开等效判定也恒有。

    接管本身就是一次状态判断——「这一刻，人判定需要接管」，与 complete/error
    等判定点同属轨道一列。合成规则：
    - 每会话一点，位置 = 接管发起时刻（实体键 pressed 真值优先——那是「觉得
      需要接管」的一瞬间；web 触发/旧档无 pressed 退受理墙钟）；
    - state='takeover'、judge='human'（前端菱形点 + 「接管」色）；
    - 会话有理由（reason 必填弹窗/事后补录）→ 理由照带，tooltip/详情可见；
    - 会话区间内已有「接管等效判定」（triggered_by='takeover' 的真实判定
      行——它已带理由与「接」角标）→ 不重复合成，一点一当；
    - 契约键与 build_watcher_track 全量同形（缺失置 null），视频帧绑定走
      time 兜底档（无锚点 → null，一等退路）。pressed 早于 run 起点的时钟
      毛刺钳进呈现边界。"""
    sessions = aggregate_takeover_sessions(takeover_events, ended_ms)
    if not sessions:
        return []
    # 等效判定底稿的时刻集合：落在会话区间内即「本会话已标」。
    equivalent_ms = [w.get("at_ms") for w in watchers or []
                     if w.get("triggered_by") == "takeover"
                     and isinstance(w.get("at_ms"), int)]
    marks = []
    for session in sessions:
        start = session.get("start_ms")
        if start is None:
            continue
        end = session.get("end_ms")
        if not isinstance(end, int):
            end = start
        if any(start <= at_ms <= end for at_ms in equivalent_ms):
            continue
        at_ms = session.get("pressed_ms")
        if not isinstance(at_ms, int):
            at_ms = start
        if isinstance(started_ms, int):
            at_ms = max(started_ms, at_ms)
        if isinstance(ended_ms, int):
            at_ms = min(ended_ms, at_ms)
        video_frame = None
        binding, skew_ms = "none", None
        if video_anchor is not None:
            slot = _video_slot(at_ms, video_anchor)
            if slot is not None:
                video_frame, binding = slot, "time"
        marks.append({
            "at_ms": at_ms,
            "state": "takeover",
            "judge": "human",
            "triggered_by": None, "takeover": None,
            "false_positive": None, "cancelled_action": None,
            "cancelled_at_unix_ms": None, "confirmed_at_unix_ms": None,
            "phase": "takeover",
            "reason": session.get("reason"),
            "instruction": None, "seq": None, "step": None, "episode": None,
            "depth": None, "count": None, "need": None, "enforced": None,
            "note": None, "resolved": None, "infer_s": None, "finish": None,
            "snap_md5": None, "snap_ts_unix_ms": None, "snap_ts_source": None,
            "video_frame": video_frame, "video_binding": binding,
            "binding_skew_ms": skew_ms,
            "initial_ts_unix_ms": None, "initial_video_frame": None,
            "initial_video_binding": None, "initial_binding_skew_ms": None,
            "output": None, "judge_frame": None,
        })
    return marks


# ---------------------------------------------------------------------------
# Instructions 轨道
# ---------------------------------------------------------------------------

def extract_mail_anchors(mail_events, task_id):
    """录制包 mail.jsonl（全局 outbox 字节切片，混其它 run 的邮件）→ 指令边界
    锚点。返回 (step_mails, result_steps, single_verdict)：

    - step_mails：[{completed_step, ts_unix_ms}]——task_step 邮件按 task_id 字段
      过滤，同 completed_step 取首条（步推进只发生一次，重复只可能是补寄）。
    - result_steps：最后一条带非空 steps 台账的 task_result.steps（终局邮件可能
      补寄，取最终版）。
    - single_verdict：最后一条 task_result 的顶层 verdict（单块 run 无 steps
      台账时的 verdict 兜底）。
    """
    step_mails, result_steps, verdict = [], None, None
    seen_steps = set()
    for ev in mail_events or []:
        if ev.get("task_id") != task_id:
            continue  # outbox 切片混行：只认本 run 的邮件
        name = ev.get("event")
        if name == "task_step":
            step = _int_or_none(ev.get("completed_step"))
            ts = _int_or_none(ev.get("ts_unix_ms"))
            if step is None or ts is None or step in seen_steps:
                continue
            seen_steps.add(step)
            step_mails.append({"completed_step": step, "ts_unix_ms": ts})
        elif name == "task_result":
            verdict = ev.get("verdict") or verdict
            steps = ev.get("steps")
            if isinstance(steps, list) and steps:
                result_steps = steps
    step_mails.sort(key=lambda mail: mail["ts_unix_ms"])
    return step_mails, result_steps, verdict


def _instruction_texts(run_meta):
    """指令文本清单：run.instructions 非空数组 → 多步；否则单块（文本取
    instruction → task → detail 的首个非空）。返回 (texts, 是否多步)。"""
    raw = run_meta.get("instructions")
    if isinstance(raw, list):
        texts = [str(text) for text in raw if str(text or "").strip()]
        if texts:
            return texts, True
    text = run_meta.get("instruction") or run_meta.get("task") \
        or run_meta.get("detail") or ""
    return [str(text)], False


def _ledger_by_id(result_steps):
    """task_result.steps 台账 → {id: step}（同 id 取首条）。"""
    ledger = {}
    for step in result_steps or []:
        if not isinstance(step, dict):
            continue
        step_id = _int_or_none(step.get("id"))
        if step_id is not None and step_id not in ledger:
            ledger[step_id] = step
    return ledger


def _human_judge_step_ends(input_events):
    """events.jsonl 里人工判定确认时刻 → {step: end_ms}。

    人工判定（watcher.assisted/human 档）的多步 run，watcher.log 的判定事件不带
    step、task_step 邮件常关、task_result 台账 steps 也常空——三种旧边界源全面
    落空时，指令轨道会把第 1 步撑满全程、2..N 步塌成终点零宽点（事故
    run-5c1c652cfc16 正是如此，6 步只剩 1 块）。操作员每步点「完成/失败」的
    确认是真边界，落盘在 events.jsonl（kind=input.judgment & confirmed）：
    step==k 的确认时刻 = 第 k 步的结束、第 k+1 步的开始。
    只收录 complete/error（mistake 走纠偏、不推进步序，不收录）；同 step 多次
    确认取最后一条（终态推进）。"""
    ends = {}
    for ev in input_events or []:
        if not isinstance(ev, dict) or ev.get("kind") != "input.judgment":
            continue
        data = ev.get("data")
        if not isinstance(data, dict) or not data.get("confirmed"):
            continue
        if str(data.get("action") or "") not in ("complete", "error"):
            continue
        step = _int_or_none(data.get("step"))
        at = _float_or_none(ev.get("at"))
        if step is None or at is None:
            continue
        ends[step] = int(round(at * 1000.0))
    return ends


def build_instruction_track(run_meta, started_ms, ended_ms, watcher_track,
                            step_mails, result_steps, single_verdict=None,
                            human_end=None):
    """instructions 轨道组装（规则见模块头「1.」）。

    started_ms 缺失（run.json 缺失/损坏）时没有任何区间锚点，诚实返回空轨道。"""
    if started_ms is None:
        return []
    texts, multi = _instruction_texts(run_meta)
    ledger = _ledger_by_id(result_steps)
    hi = ended_ms if ended_ms is not None else started_ms
    # task_step 邮件边界：completed_step==k 的 ts 是第 k 步的**结束**边界、
    # 同时是第 k+1 步的**开始**边界（步推进在同一时刻发生）。
    mail_end = {mail["completed_step"]: mail["ts_unix_ms"] for mail in step_mails or []}
    # 人工判定确认边界（events.jsonl 派生；语义同 mail_end：step==k 的时刻=
    # 第 k 步结束 = 第 k+1 步开始）。模型 run 的 judge_start 恒先行命中，
    # 此边界只在人工判定 run 三源全落空时兜底，不影响既有模型 run。
    human_end = human_end or {}
    # 首条 step==k 的判定派发时刻（watcher_track 已按 at_ms 排序且稳定保序）。
    judge_start = {}
    for item in watcher_track or []:
        if item.get("phase") != "watcher_judge":
            continue
        step = item.get("step")
        if step is not None and step not in judge_start:
            judge_start[step] = item.get("at_ms")
    # 台账累加边界：started + 前序步 elapsed_s 累加。任何前序步缺 elapsed_s 就
    # 中断——缺一环的累加和是系统性偏短的伪边界，宁可退到「无边界」诚实呈现。
    ledger_start = {1: started_ms}
    acc = started_ms
    for step in range(1, len(texts)):
        elapsed = _float_or_none((ledger.get(step) or {}).get("elapsed_s"))
        if elapsed is None:
            break
        acc += int(round(elapsed * 1000.0))
        ledger_start[step + 1] = acc

    def _start(step):
        # 第 1 步恒从 run 起点开始——指令先于动作：run 一开局指令就挂起，
        # 首拍采集/推理就是「在执行这条指令」（旧实现把步 1 挂在首条判定派发
        # 时刻，判定节拍 ~3s，指令块凭空缺开头一截）。
        if step == 1:
            return started_ms, True
        ts = judge_start.get(step)
        if ts is None:
            ts = mail_end.get(step - 1)
        if ts is None:
            ts = human_end.get(step - 1)
        if ts is None:
            ts = ledger_start.get(step)
        # 返回 (起点, 是否真实边界)。完全无边界信息（= run 结束都没推进到这
        # 一步，判定头从未对它开判）的后续步诚实地标 False——它们不回头咬
        # 前面有真实边界的步的区间，而是折叠到呈现终点（hi）落成零宽标记。
        return (ts if ts is not None else hi, ts is not None)

    starts, real = zip(*[_start(step) for step in range(1, len(texts) + 1)])
    starts = list(starts)
    # 步序单调归一（plan 只向前推进）：乱序真实边界（时钟回拨/手写日志）
    # 后步起点不早于前步；无边界步的 hi 起点天然是最大值，不受影响。
    for index in range(1, len(starts)):
        starts[index] = max(starts[index], starts[index - 1])
    items = []
    for index, text in enumerate(texts):
        step = index + 1
        # 全部 clamp 到 [started, ended] 且保证 end >= start：最多压成零宽，
        # 绝不产生倒挂区间。
        start_ms = max(started_ms, min(hi, starts[index]))
        if not real[index]:
            # 无边界步：零宽贴呈现终点（hi），不吃前面有边界步的尾巴
            #（事故 run-3daef1b74e32：跑到一半的步 3 被未执行步 5 吞成零宽）。
            end_ms = start_ms
        elif step < len(texts):
            # 有边界步的终点 = 下一个真实边界步的起点；往后全是零宽步
            #（run 在我这步被打断/结束）时，自己吃到呈现终点 hi。
            nxt = next(
                (starts[j] for j in range(index + 1, len(texts)) if real[j]),
                None)
            end_ms = nxt if nxt is not None else hi
        else:
            end_ms = mail_end.get(step)  # 最后一步的 task_step 邮件是自然终点
            if end_ms is None:
                end_ms = human_end.get(step)  # 人工确认 = 最后一步自然终点
        end_ms = max(start_ms, min(hi, end_ms if end_ms is not None else hi))
        entry = ledger.get(step)
        if entry is not None:
            verdict = entry.get("verdict")
            corrections = _int_or_none(entry.get("corrections"))
        elif not multi:
            # 单块 run：无 steps 台账时用终局邮件的顶层 verdict 兜底。
            verdict, corrections = single_verdict, None
        else:
            verdict, corrections = None, None
        items.append({
            "index": index, "text": text,
            "start_ms": start_ms, "end_ms": end_ms,
            "verdict": verdict, "corrections": corrections,
        })
    return items


def goal_execution_track(events, end_ms):
    """Keep the issued goal identity at execution time, never rewrite it from a later Plan."""
    records = sorted((e for e in events or [] if e.get("phase") == "execution_goal"
                      and isinstance(e.get("ts"), (float, int)) and e.get("goal_id")), key=lambda e:e["ts"])
    result = []
    for e in records:
        key = (e["goal_id"], e.get("instruction"))
        if result and (result[-1]["goal_id"], result[-1]["text"]) == key:
            continue
        at = round(e["ts"] * 1000)
        if result:
            result[-1]["end_ms"] = at
        result.append({"index": len(result), "goal_id": e["goal_id"], "text": e.get("instruction", ""),
                       "start_ms": at, "end_ms": max(at, end_ms or at), "verdict": None, "corrections": None})
    return result


# ---------------------------------------------------------------------------
# Instruction changes (requested vs physically effective)
# ---------------------------------------------------------------------------

#: Categories exposed on the instruction-change track.  ``manual_edit`` means
#: a hot edit of the active instruction (usually an explicit Plan replace), not
#: a Plan step advance and not a mistake-correction overlay.
INSTRUCTION_CHANGE_CATEGORIES = frozenset({
    "manual_edit", "plan_step", "mistake_correction",
    "correction_return", "unknown",
})

_IDENTITY_FIELDS = (
    "instruction", "mode", "goal_id", "step_id", "correction_episode",
    "revision",
)


def _norm_instruction_identity(value):
    """Normalize a durable instruction identity from vla.log/transition events.

    ``snapshot_seq`` is deliberately dropped: it is a process-local callback
    ordering token, not evidence about the physical instruction.  Missing
    fields stay ``None`` so replay can say "unknown" instead of inventing them.
    """
    if not isinstance(value, dict):
        return None
    identity = {}
    for field in _IDENTITY_FIELDS:
        if field in ("step_id", "correction_episode", "revision"):
            identity[field] = _int_or_none(value.get(field))
        else:
            raw = value.get(field)
            identity[field] = str(raw) if raw is not None else None
    return identity


def _instruction_identity_key(identity):
    """Semantic key: revision is audit metadata, not a physical change."""
    if not isinstance(identity, dict):
        return ()
    return tuple(
        "" if identity.get(field) is None else str(identity.get(field))
        for field in _IDENTITY_FIELDS if field != "revision"
    )


def _identity_has_value(identity):
    return isinstance(identity, dict) and any(
        identity.get(field) not in (None, "") for field in _IDENTITY_FIELDS)


def _merge_identity_fields(target, source):
    if not isinstance(target, dict) or not isinstance(source, dict):
        return target
    for field in _IDENTITY_FIELDS:
        if target.get(field) is None and source.get(field) is not None:
            target[field] = source[field]
    return target


def _instruction_event_ms(event):
    """Return (wall_ms, provenance) for an audit event.

    New RTC events carry explicit requested/ACK/cancel/degrade wall clocks.
    Older records only have ``ts`` seconds (motion_loop) or nothing; no clock
    is invented here.
    """
    if not isinstance(event, dict):
        return None, None
    for key in (
        "ack_received_at_unix_ms",
        "applied_at_unix_ms", "cancelled_at_unix_ms",
        "degraded_at_unix_ms", "observed_at_unix_ms",
        "requested_at_unix_ms",
        "ts_unix_ms", "at_unix_ms",
    ):
        value = _int_or_none(event.get(key))
        if value is not None and value > 0:
            return value, key
    for key in ("requested_wall", "ts", "at"):
        value = _float_or_none(event.get(key))
        if value is None:
            continue
        if key == "at" and value > 1e11:
            return int(value), key
        return int(round(value * 1000.0)), key
    return None, None


def _watcher_event_ms(event, started_ms):
    value = resolve_watcher_ms(event if isinstance(event, dict) else {}, {},
                               started_ms)
    return value, ("watcher_clock" if value is not None else "unknown")


def _instruction_chunk_windows(vla_events, started_ms):
    """Measured RTC chunk windows with their committed instruction identity."""
    windows = []
    for event in vla_events or []:
        if not isinstance(event, dict) or event.get("phase") != "rtc_chunk_window":
            continue
        cycle = _int_or_none(event.get("cycle"))
        first = _int_or_none(event.get("exec_first_unix_ms"))
        last = _int_or_none(event.get("exec_last_unix_ms"))
        if (cycle is None or first is None or last is None
                or first <= 0 or last < first):
            continue
        if started_ms is not None and not (-86_400_000 <= first - started_ms <= 86_400_000):
            continue
        if last - first > 86_400_000:
            continue
        commit_revision = _int_or_none(event.get("commit_plan_revision"))
        plan_revision = _int_or_none(event.get("plan_revision"))
        identity = _norm_instruction_identity({
            "instruction": event.get("instruction"),
            "mode": event.get("instruction_mode"),
            "goal_id": event.get("goal_id"),
            "step_id": event.get("step_id"),
            "correction_episode": event.get("correction_episode"),
            "revision": commit_revision if commit_revision is not None else plan_revision,
        })
        if not _identity_has_value(identity):
            continue
        windows.append({
            "cycle": cycle,
            "identity": identity,
            "key": _instruction_identity_key(identity),
            "text": identity.get("instruction"),
            "start_ms": first,
            "end_ms": last,
            "request_id": str(event.get("request_id") or ""),
            "load_request_id": str(event.get("load_request_id") or ""),
            "session_id": str(event.get("session_id") or "") or None,
            "executed_steps": _int_or_none(event.get("executed_steps")),
        })
    windows.sort(key=lambda item: (item["start_ms"], item["end_ms"], item["cycle"]))
    return windows


def _effective_instruction_segments(windows, ended_ms):
    """Group measured command windows into contiguous effective runs.

    A run is split whenever the measured command identity changes.  The last
    run deliberately extends to the presentation/run end: the final applied
    instruction governs until the run stops even when inference leaves gaps.
    """
    if not windows:
        return []
    runs = []
    for window in windows:
        if runs and runs[-1]["key"] == window["key"]:
            run = runs[-1]
            run["end_ms"] = max(run["end_ms"], window["end_ms"])
            run["last_cycle"] = window["cycle"]
            if window["load_request_id"]:
                run["load_request_ids"].add(window["load_request_id"])
            if window["request_id"]:
                run["request_ids"].add(window["request_id"])
            if window["session_id"] and not run["session_id"]:
                run["session_id"] = window["session_id"]
        else:
            runs.append({
                "key": window["key"],
                "identity": dict(window["identity"]),
                "text": window["text"],
                "start_ms": window["start_ms"],
                "end_ms": window["end_ms"],
                "first_cycle": window["cycle"],
                "last_cycle": window["cycle"],
                "request_ids": {window["request_id"]} if window["request_id"] else set(),
                "load_request_ids": (
                    {window["load_request_id"]}
                    if window["load_request_id"] else set()),
                "session_id": window["session_id"],
            })
    segments = []
    for index, run in enumerate(runs):
        if index + 1 < len(runs):
            next_start = runs[index + 1]["start_ms"]
            end_ms = next_start if next_start >= run["end_ms"] else run["end_ms"]
        else:
            end_ms = run["end_ms"]
            if ended_ms is not None and ended_ms >= run["start_ms"]:
                end_ms = max(end_ms, ended_ms)
        if end_ms < run["start_ms"]:
            end_ms = run["start_ms"]
        segments.append({
            "index": len(segments),
            "text": run["text"],
            "goal_id": run["identity"].get("goal_id"),
            "step_id": run["identity"].get("step_id"),
            "mode": run["identity"].get("mode"),
            "correction_episode": run["identity"].get("correction_episode"),
            "revision": run["identity"].get("revision"),
            "start_ms": run["start_ms"],
            "end_ms": end_ms,
            "timing": "measured",
            "time_source": "rtc_chunk_window",
            "first_cycle": run["first_cycle"],
            "last_cycle": run["last_cycle"],
            "session_id": run["session_id"],
            "request_ids": sorted(run["request_ids"]),
            "load_request_ids": sorted(run["load_request_ids"]),
            "change_id": None,
            "_key": run["key"],
        })
    return segments


def _normalize_plan_updates(plan_updates):
    """plan_updates.jsonl → effective Plan edits we can put on the lane.

    Plan updates are durable *intent*: a successful write does not prove the
    device loaded it.  The builder therefore keeps them as requested/pending
    evidence until an RTC applied event or measured command window matches.
    """
    records = []
    for raw in plan_updates or []:
        if not isinstance(raw, dict):
            continue
        change = raw.get("change") if isinstance(raw.get("change"), dict) else {}
        operation = str(raw.get("operation") or change.get("operation") or "").strip().lower()
        if operation not in ("update", "switch", "replace"):
            continue
        new_text = None
        old_text = None
        if operation in ("update", "switch"):
            new_text = (change.get("instruction") or change.get("after")
                        or raw.get("instruction"))
            old_text = change.get("before")
        else:
            replacement = change.get("replacement")
            if replacement is None:
                replacement = change.get("instructions")
            if isinstance(replacement, list) and replacement:
                new_text = replacement[0]
            elif change.get("instruction") is not None:
                new_text = change.get("instruction")
        if not isinstance(new_text, str) or not new_text.strip():
            continue
        at_ms, at_source = _instruction_event_ms(raw)
        records.append({
            "operation": operation,
            "revision": _int_or_none(raw.get("revision")),
            "new_text": new_text,
            "old_text": str(old_text) if isinstance(old_text, str) else None,
            "at_ms": at_ms,
            # This record is the Plan audit write itself; keep one provenance
            # label even when the raw clock key was ``at``.
            "at_source": "plan_updates",
            "source": str(raw.get("source") or "runtime_api"),
        })
    records.sort(key=lambda item: (item["at_ms"] is None, item["at_ms"] or 0))
    return records


def _classify_instruction_change(old, new, phases, plan_operation=None):
    """Return (category, subtype, basis) from durable evidence only."""
    old = old if isinstance(old, dict) else {}
    new = new if isinstance(new, dict) else {}
    old_mode = old.get("mode")
    new_mode = new.get("mode")
    phases = phases or set()
    if phases & {"correction_done"}:
        return "correction_return", "return", "watcher correction_done"
    if old_mode == "correction" and new_mode == "step":
        return "correction_return", "return", "correction overlay released"
    if phases & {"correction_start", "correction_apply"} or new_mode == "correction":
        subtype = "enter" if old_mode != "correction" else "update"
        return "mistake_correction", subtype, "correction overlay identity"
    if "step_advance" in phases:
        return "plan_step", None, "watcher step advance"
    old_step = old.get("step_id")
    new_step = new.get("step_id")
    if old_step is not None and new_step is not None and old_step != new_step:
        return "plan_step", None, "step_id changed"
    if plan_operation in ("update", "switch", "replace"):
        basis = f"plan operation={plan_operation}"
        if plan_operation == "replace":
            basis += "; active step position preserved"
        return "manual_edit", None, basis
    if (old and new and _instruction_identity_key(old)
            != _instruction_identity_key(new)):
        if (old_step is not None and new_step is not None
                and old_step == new_step):
            return "manual_edit", None, (
                "semantic identity changed within the same step")
        return "unknown", None, (
            "semantic identity changed without step/mode evidence")
    return "unknown", None, "insufficient evidence"


def build_instruction_change_track(run_meta, started_ms, ended_ms, watcher_events,
                                   vla_events, plan_updates=None):
    """Build requested/effective instruction changes + measured effective runs.

    Sources are joined without inventing measurements:

    * RTC transition events carry old/new identity, reason/source, session and
      request ids; new records also carry explicit requested/ACK wall clocks.
    * ``rtc_chunk_window`` is the physical evidence.  Its first command wall
      clock is the preferred *effective* boundary; a transition ACK alone is
      never presented as "commands started".
    * ``plan_updates.jsonl`` is durable intent; it may fill a requested time or
      the new/old text, but never creates an effective segment by itself.
    * watcher step/correction phases classify the change and provide clock
      anchors when vla.log lacked them.

    Returns ``(changes, effective_segments)``.  Older records with no clock or
    no command window keep ``None`` + an explicit provenance string.
    """
    if started_ms is None:
        return [], []
    hi = ended_ms if ended_ms is not None else started_ms
    windows = _instruction_chunk_windows(vla_events, started_ms)
    effective = _effective_instruction_segments(windows, ended_ms)
    plan_records = _normalize_plan_updates(plan_updates)

    executions = []
    for event in vla_events or []:
        if not isinstance(event, dict) or event.get("phase") != "execution_goal":
            continue
        at_ms, at_source = _instruction_event_ms(event)
        identity = _norm_instruction_identity(event.get("instruction_identity"))
        fallback = _norm_instruction_identity({
            "instruction": event.get("instruction"),
            "mode": event.get("instruction_mode"),
            "goal_id": event.get("goal_id"),
            "step_id": event.get("step_id"),
            "correction_episode": event.get("correction_episode"),
            "revision": event.get("plan_revision"),
        })
        if identity is None:
            identity = fallback
        elif fallback is not None:
            _merge_identity_fields(identity, fallback)
        if at_ms is None or not _identity_has_value(identity):
            continue
        executions.append({"at_ms": at_ms, "time_source": at_source,
                           "identity": identity})
    executions.sort(key=lambda item: item["at_ms"])

    handoffs = {}
    for event in vla_events or []:
        if not isinstance(event, dict) or event.get("phase") != "rtc_stream_handoff":
            continue
        request_id = str(event.get("request_id") or "")
        if not request_id:
            continue
        at_ms, source = _instruction_event_ms(event)
        handoffs[request_id] = {"at_ms": at_ms, "time_source": source,
                                "cycle": _int_or_none(event.get("cycle"))}

    episodes = []

    def _new_episode(old=None, new=None, requested_ms=None,
                     requested_source=None, source=None, reason=None):
        episode = {
            "id": "", "index": 0,
            "category": "unknown", "subtype": None, "category_basis": "",
            "status": "pending",
            "old": dict(old) if isinstance(old, dict) else None,
            "new": dict(new) if isinstance(new, dict) else None,
            "old_text": None, "new_text": None,
            "revision": None, "correction_episode": None,
            "parent_goal_id": None,
            "session_id": None, "request_id": None, "source_request_id": None,
            "reason": reason, "source": source,
            "requested_ms": requested_ms,
            "requested_time_source": requested_source,
            "requested_estimated": requested_source in ("execution_goal",),
            "applied_ms": None, "applied_time_source": None,
            "effective_ms": None, "effective_end_ms": None,
            "effective_time_source": None, "effective_estimated": True,
            "timing": "unknown",
            "cycle": None, "window_cycle": None,
            "physical_order": 0,
            "events": [],
            "_seq": len(episodes),
            "_phases": set(),
            "_plan_operation": None,
            "_request_ids": set(),
            "_event_keys": set(),
            "_race": None,
        }
        episodes.append(episode)
        return episode

    def _find_episode(new=None, old=None, at_ms=None, request_id=None,
                      by_text=None, revision=None, window_ms=15000):
        request_id = request_id or ""
        matches = []
        for episode in episodes:
            if request_id and request_id in episode["_request_ids"]:
                return episode
            episode_new = episode.get("new") or {}
            episode_old = episode.get("old") or {}
            if by_text is not None and episode_new.get("instruction") == by_text:
                if (revision is None
                        or episode_new.get("revision") in (None, revision)
                        or episode.get("revision") in (None, revision)):
                    matches.append(episode)
                    continue
            if new is not None and episode.get("new") is not None \
                    and _instruction_identity_key(episode["new"]) \
                    == _instruction_identity_key(new):
                matches.append(episode)
                continue
            if (old is not None and new is not None
                    and episode.get("old") is not None
                    and _instruction_identity_key(episode_old)
                    == _instruction_identity_key(old)
                    and _instruction_identity_key(episode_new)
                    == _instruction_identity_key(new)):
                matches.append(episode)
        if not matches:
            return None
        if at_ms is not None:
            def distance(episode):
                values = [episode.get("requested_ms"), episode.get("applied_ms"),
                          episode.get("effective_ms")]
                distances = [abs(value - at_ms) for value in values
                             if isinstance(value, (int, float))]
                return min(distances) if distances else 10 ** 18
            matches.sort(key=lambda episode: (distance(episode), -episode["_seq"]))
            if distance(matches[0]) <= window_ms:
                return matches[0]
        matches.sort(key=lambda episode: -episode["_seq"])
        return matches[0]

    def _set_requested(episode, at_ms, source, estimated=False):
        if at_ms is None:
            return
        # An explicit RTC request clock outranks a plan_updates audit write,
        # which outranks the first execution_goal observation.  Within one
        # rank keep the earliest clock.
        ranks = {
            "requested_at_unix_ms": 50,
            "ts": 45,
            "watcher_step_advance": 40,
            "watcher_correction": 40,
            "watcher_clock": 40,
            "plan_updates": 30,
            "execution_goal": 20,
            "unknown": 0,
        }
        source = source or "unknown"
        new_rank = ranks.get(source, 10)
        old_rank = ranks.get(episode.get("requested_time_source") or "unknown", 0)
        if (episode["requested_ms"] is None or new_rank > old_rank
                or (new_rank == old_rank and at_ms < episode["requested_ms"])):
            episode["requested_ms"] = at_ms
            episode["requested_time_source"] = source
            episode["requested_estimated"] = bool(
                estimated or source == "execution_goal")

    def _add_event(episode, kind, at_ms, *, source=None, old=None, new=None,
                   time_source=None, request_id=None, session_id=None,
                   reason=None, error=None, committed=None, desired=None):
        key = (kind, at_ms, _instruction_identity_key(old),
               _instruction_identity_key(new))
        if key in episode["_event_keys"]:
            return
        episode["_event_keys"].add(key)
        event = {
            "type": kind, "at_ms": at_ms,
            "time_source": time_source or "unknown",
            "source": source, "reason": reason,
            "old": dict(old) if isinstance(old, dict) else None,
            "new": dict(new) if isinstance(new, dict) else None,
            "committed": dict(committed) if isinstance(committed, dict) else None,
            "desired": dict(desired) if isinstance(desired, dict) else None,
            "request_id": request_id, "session_id": session_id,
            "error": error,
        }
        episode["events"].append(event)
        episode["_phases"].add(kind)
        if request_id:
            episode["request_id"] = episode["request_id"] or request_id
            episode["_request_ids"].add(request_id)
        if session_id:
            episode["session_id"] = episode["session_id"] or session_id
        if source and not episode["source"]:
            episode["source"] = source
        if reason and not episode["reason"]:
            episode["reason"] = reason

    def _identity_before(at_ms, *, step_id=None, mode=None):
        candidates = [item for item in executions
                      if at_ms is not None and item["at_ms"] <= at_ms]
        if step_id is not None:
            candidates = [item for item in candidates
                          if item["identity"].get("step_id") == step_id]
        if mode is not None:
            candidates = [item for item in candidates
                          if item["identity"].get("mode") == mode]
        if candidates:
            return dict(candidates[-1]["identity"])
        # Measured chunk windows are also identity evidence when vla.log did
        # not emit execution_goal (or the run used a different writer).
        window_candidates = [window for window in windows
                             if at_ms is not None and window["start_ms"] <= at_ms]
        if step_id is not None:
            window_candidates = [window for window in window_candidates
                                 if window["identity"].get("step_id") == step_id]
        if mode is not None:
            window_candidates = [window for window in window_candidates
                                 if window["identity"].get("mode") == mode]
        if window_candidates:
            return dict(window_candidates[-1]["identity"])
        for episode in reversed(episodes):
            identity = episode.get("new")
            if not isinstance(identity, dict):
                continue
            if step_id is not None and identity.get("step_id") != step_id:
                continue
            if mode is not None and identity.get("mode") != mode:
                continue
            return dict(identity)
        return None

    def _identity_after(at_ms, *, step_id=None, mode=None):
        for item in executions:
            if at_ms is not None and item["at_ms"] < at_ms:
                continue
            identity = item["identity"]
            if step_id is not None and identity.get("step_id") != step_id:
                continue
            if mode is not None and identity.get("mode") != mode:
                continue
            return dict(identity)
        for window in windows:
            if at_ms is not None and window["start_ms"] < at_ms:
                continue
            identity = window["identity"]
            if step_id is not None and identity.get("step_id") != step_id:
                continue
            if mode is not None and identity.get("mode") != mode:
                continue
            return dict(identity)
        return None

    def _infer_requested_ms(event, new, old):
        at_ms, source = _instruction_event_ms(event)
        if at_ms is not None:
            return at_ms, source
        new = new if isinstance(new, dict) else {}
        revision = new.get("revision")
        text = new.get("instruction")
        for record in plan_records:
            if record["at_ms"] is None:
                continue
            if (record["revision"] == revision
                    or (record["new_text"] == text and text)):
                return record["at_ms"], "plan_updates"
        for watcher_event in watcher_events or []:
            if not isinstance(watcher_event, dict):
                continue
            phase = watcher_event.get("phase")
            if phase == "watcher_step_advance":
                if (new.get("step_id") is not None
                        and watcher_event.get("step") == new.get("step_id")
                        and watcher_event.get("instruction") == text):
                    ms, _ = _watcher_event_ms(watcher_event, started_ms)
                    if ms is not None:
                        return ms, "watcher_step_advance"
            elif phase in ("watcher_correction_start", "watcher_correction_apply"):
                if (new.get("mode") == "correction"
                        and watcher_event.get("episode") == new.get("correction_episode")
                        and watcher_event.get("step") == new.get("step_id")):
                    ms, _ = _watcher_event_ms(watcher_event, started_ms)
                    if ms is not None:
                        return ms, "watcher_correction"
        for item in executions:
            if _instruction_identity_key(item["identity"]) \
                    == _instruction_identity_key(new):
                return item["at_ms"], "execution_goal"
        return None, "unknown"

    # 1) RTC transition audit events (requested → applied/raced/cancelled/degraded).
    for event in vla_events or []:
        if not isinstance(event, dict):
            continue
        phase = event.get("phase")
        if phase not in (
            "rtc_instruction_transition_requested",
            "rtc_instruction_transition_applied",
            "rtc_instruction_transition_superseded",
            "rtc_instruction_transition_cancelled",
            "rtc_instruction_transition_degraded",
            "rtc_instruction_transition_deferred",
            "instruction_transition",
            "cycle_instruction_transition",
            "cycle_instruction_transition_deferred",
        ):
            continue
        old = _norm_instruction_identity(event.get("old") or event.get("baseline"))
        new = _norm_instruction_identity(event.get("new") or event.get("desired"))
        if new is None:
            new = _norm_instruction_identity(event.get("applied"))
        if phase == "rtc_instruction_transition_superseded":
            committed = _norm_instruction_identity(event.get("committed"))
            desired = _norm_instruction_identity(event.get("desired"))
            if desired is None:
                continue
            episode = _find_episode(new=desired, at_ms=None,
                                    request_id=event.get("request_id"))
            if episode is None:
                episode = _new_episode(old=committed, new=desired)
            at_ms, source = _instruction_event_ms(event)
            if at_ms is None:
                handoff = handoffs.get(str(event.get("request_id") or ""))
                if handoff is not None and handoff["at_ms"] is not None:
                    at_ms = handoff["at_ms"]
                    source = "handoff_ack"
            _add_event(episode, "superseded", at_ms,
                       source=str(event.get("source") or "rtc"),
                       old=committed, new=desired,
                       time_source=source or "unknown",
                       request_id=str(event.get("request_id") or "") or None,
                       session_id=str(event.get("session_id") or "") or None,
                       reason=event.get("reason"))
            episode["_race"] = {
                "committed": committed, "desired": desired, "at_ms": at_ms,
                "time_source": source or "unknown",
            }
            _merge_identity_fields(episode["new"], desired)
            continue
        if phase == "rtc_instruction_transition_cancelled":
            old_event = _norm_instruction_identity(event.get("old"))
            new_event = _norm_instruction_identity(event.get("new"))
            target = old_event
            episode = _find_episode(new=target, at_ms=None,
                                    request_id=event.get("request_id"))
            if episode is None:
                episode = _new_episode(old=new_event, new=target)
            at_ms, source = _instruction_event_ms(event)
            _add_event(episode, "cancelled", at_ms,
                       source=str(event.get("source") or "rtc"),
                       old=old_event, new=new_event,
                       time_source=source or "unknown",
                       request_id=str(event.get("request_id") or "") or None,
                       session_id=str(event.get("session_id") or "") or None,
                       reason=event.get("reason"))
            episode["status"] = "cancelled"
            continue
        if phase == "rtc_instruction_transition_degraded":
            episode = _find_episode(new=new, at_ms=None,
                                    request_id=event.get("request_id"))
            if episode is None:
                episode = _new_episode(old=old, new=new)
            at_ms, source = _instruction_event_ms(event)
            _add_event(episode, "degraded", at_ms,
                       source=str(event.get("source") or "rtc"),
                       old=old, new=new, time_source=source or "unknown",
                       request_id=str(event.get("request_id") or "") or None,
                       session_id=str(event.get("session_id") or "") or None,
                       reason=event.get("reason"), error=event.get("error"))
            episode["status"] = "degraded"
            continue
        if new is None:
            continue
        episode = _find_episode(new=new, old=old, at_ms=None,
                                request_id=event.get("request_id"))
        if episode is None:
            episode = _new_episode(old=old, new=new)
        requested_ms, requested_source = _infer_requested_ms(event, new, old)
        _set_requested(episode, requested_ms, requested_source,
                       estimated=requested_source == "execution_goal")
        if old is not None:
            _merge_identity_fields(episode["old"], old)
        _merge_identity_fields(episode["new"], new)
        if phase in ("rtc_instruction_transition_requested", "instruction_transition"):
            _add_event(episode, "requested", requested_ms,
                       source=str(event.get("source") or "rtc"),
                       old=old, new=new,
                       time_source=requested_source or "unknown",
                       request_id=str(event.get("request_id") or "") or None,
                       session_id=str(event.get("session_id") or "") or None,
                       reason=event.get("reason"))
        elif phase in ("rtc_instruction_transition_applied",):
            at_ms, source = _instruction_event_ms(event)
            if at_ms is None:
                handoff = handoffs.get(str(event.get("request_id") or ""))
                if handoff is not None and handoff["at_ms"] is not None:
                    at_ms = handoff["at_ms"]
                    source = "handoff_ack"
            _add_event(episode, "applied", at_ms,
                       source=str(event.get("source") or "rtc"),
                       old=old, new=new, time_source=source or "unknown",
                       request_id=str(event.get("request_id") or "") or None,
                       session_id=str(event.get("session_id") or "") or None,
                       reason=event.get("reason"))
            if at_ms is not None:
                episode["applied_ms"] = at_ms
                episode["applied_time_source"] = source or "unknown"
            cycle = _int_or_none(event.get("cycle"))
            if cycle is not None:
                episode["cycle"] = cycle
        else:
            observed_ms, observed_source = _instruction_event_ms(event)
            _add_event(episode, "deferred" if "deferred" in phase else "observed",
                       observed_ms,
                       source=str(event.get("source") or "rtc"),
                       old=old, new=new,
                       time_source=observed_source or "unknown",
                       session_id=str(event.get("session_id") or "") or None,
                       reason=event.get("reason"))

    # 2) execution_goal fallback: older vla.log has no transition events but
    #    still records the identity that governed each inference.
    previous = None
    for item in executions:
        identity = item["identity"]
        if previous is None:
            previous = item
            continue
        if _instruction_identity_key(previous["identity"]) \
                == _instruction_identity_key(identity):
            previous = item
            continue
        episode = _find_episode(new=identity, old=previous["identity"],
                                at_ms=item["at_ms"])
        if episode is None:
            episode = _new_episode(old=previous["identity"], new=identity)
        _set_requested(episode, item["at_ms"], "execution_goal", estimated=True)
        _add_event(episode, "execution_goal", item["at_ms"],
                   source="vla.execution_goal",
                   old=previous["identity"], new=identity,
                   time_source="execution_goal")
        previous = item

    # 3) watcher.log step/correction phases provide category + clock evidence.
    for event in watcher_events or []:
        if not isinstance(event, dict):
            continue
        phase = event.get("phase")
        if phase not in ("watcher_step_advance", "watcher_correction_start",
                         "watcher_correction_apply", "watcher_correction_done"):
            continue
        at_ms, at_source = _watcher_event_ms(event, started_ms)
        step_id = _int_or_none(event.get("step"))
        episode_id = _int_or_none(event.get("episode"))
        if phase == "watcher_step_advance":
            completed = _int_or_none(event.get("completed_step"))
            old = _identity_before(at_ms, step_id=completed) \
                or _identity_before(at_ms)
            new = _identity_after(at_ms, step_id=step_id) \
                or _norm_instruction_identity({
                    "instruction": event.get("instruction"), "mode": "step",
                    "step_id": step_id,
                })
            episode = _find_episode(new=new, at_ms=at_ms)
            if episode is None:
                episode = _new_episode(old=old, new=new)
            _set_requested(episode, at_ms, at_source)
            _add_event(episode, "step_advance", at_ms,
                       source=str(event.get("judge") or event.get("source")
                                  or "watcher"),
                       old=old, new=new, time_source=at_source,
                       reason=event.get("reason"))
            continue
        if phase == "watcher_correction_start":
            old = _identity_before(at_ms, step_id=step_id) \
                or _identity_before(at_ms)
            new = _norm_instruction_identity({
                "instruction": None, "mode": "correction",
                "step_id": step_id, "correction_episode": episode_id,
                "goal_id": (old or {}).get("goal_id"),
            })
            episode = _find_episode(new=new, at_ms=at_ms)
            if episode is None:
                episode = _new_episode(old=old, new=new)
            _set_requested(episode, at_ms, at_source)
            _add_event(episode, "correction_start", at_ms,
                       source=str(event.get("judge") or event.get("source")
                                  or "watcher"),
                       old=old, new=new, time_source=at_source,
                       reason=event.get("mistake_reason") or event.get("reason"))
            continue
        if phase == "watcher_correction_apply":
            old = _identity_before(at_ms, step_id=step_id) \
                or _identity_before(at_ms)
            new = _norm_instruction_identity({
                "instruction": event.get("instruction"), "mode": "correction",
                "step_id": step_id, "correction_episode": episode_id,
                "goal_id": (old or {}).get("goal_id"),
            })
            episode = _find_episode(new=new, at_ms=at_ms)
            if episode is None:
                episode = _new_episode(old=old, new=new)
            _set_requested(episode, at_ms, at_source)
            _add_event(episode, "correction_apply", at_ms,
                       source=str(event.get("judge") or event.get("source")
                                  or "watcher"),
                       old=old, new=new, time_source=at_source,
                       reason=event.get("reason"))
            continue
        # correction_done: temporary overlay returns to the parent step.
        parent = _identity_after(at_ms, step_id=step_id, mode="step") \
            or _identity_after(at_ms, step_id=step_id)
        old = _identity_before(at_ms, step_id=step_id, mode="correction") \
            or _norm_instruction_identity({
                "instruction": event.get("instruction"), "mode": "correction",
                "step_id": step_id, "correction_episode": episode_id,
            })
        if parent is None and isinstance(old, dict):
            parent = _identity_before(at_ms, step_id=step_id, mode="step")
        if parent is None:
            parent = _norm_instruction_identity({
                "instruction": None, "mode": "step", "step_id": step_id,
                "goal_id": (old or {}).get("goal_id"),
            })
        episode = _find_episode(new=parent, at_ms=at_ms)
        if episode is None:
            episode = _new_episode(old=old, new=parent)
        _set_requested(episode, at_ms, at_source)
        _add_event(episode, "correction_done", at_ms,
                   source=str(event.get("judge") or event.get("source")
                              or "watcher"),
                   old=old, new=parent, time_source=at_source,
                   reason=event.get("reason") or event.get("note"))

    # 4) plan_updates.jsonl: durable intent, merged into an existing change or
    #    kept as a pending marker.  It never manufactures physical execution.
    for record in plan_records:
        episode = _find_episode(by_text=record["new_text"],
                                at_ms=record["at_ms"],
                                revision=record["revision"])
        old = _identity_before(record["at_ms"]) if record["at_ms"] else None
        new = _norm_instruction_identity({
            "instruction": record["new_text"],
            "mode": (old or {}).get("mode") if old else None,
            "goal_id": (old or {}).get("goal_id") if old else None,
            "revision": record["revision"],
        })
        if episode is None:
            episode = _new_episode(old=old, new=new)
        _set_requested(episode, record["at_ms"], record["at_source"])
        if episode.get("_plan_operation") in (None, "replace"):
            episode["_plan_operation"] = record["operation"]
        _merge_identity_fields(episode["new"], new)
        if record["old_text"] and episode.get("old") is not None:
            _merge_identity_fields(
                episode["old"], {"instruction": record["old_text"]})
        _add_event(episode, "plan_updated", record["at_ms"],
                   source=record["source"], old=episode.get("old"),
                   new=episode.get("new"), time_source=record["at_source"],
                   reason=f"plan {record['operation']}")

    # 5) Finalize identity/category/status and join measured effective runs.
    for episode in episodes:
        old = episode.get("old") or {}
        new = episode.get("new") or {}
        for event in episode["events"]:
            if event["type"] in ("requested", "applied", "execution_goal",
                                 "step_advance", "correction_apply",
                                 "correction_done", "plan_updated"):
                if event.get("old"):
                    _merge_identity_fields(old, event["old"])
                if event.get("new"):
                    _merge_identity_fields(new, event["new"])
        episode["old"] = old if _identity_has_value(old) else episode.get("old")
        episode["new"] = new if _identity_has_value(new) else episode.get("new")
        old = episode.get("old") or {}
        new = episode.get("new") or {}
        if episode["category"] == "unknown":
            category, subtype, basis = _classify_instruction_change(
                old, new, episode["_phases"], episode.get("_plan_operation"))
            episode["category"], episode["subtype"] = category, subtype
            episode["category_basis"] = basis
        if episode["subtype"] is None:
            _, subtype, basis = _classify_instruction_change(
                old, new, episode["_phases"], episode.get("_plan_operation"))
            episode["subtype"] = subtype
            if not episode["category_basis"]:
                episode["category_basis"] = basis
        old_text = old.get("instruction")
        new_text = new.get("instruction")
        if old_text is None and _identity_has_value(old):
            previous_identity = _identity_before(episode["requested_ms"])
            if previous_identity is not None:
                old_text = previous_identity.get("instruction")
        if new_text is None and episode.get("_plan_operation") is not None:
            for record in plan_records:
                if record["revision"] == new.get("revision"):
                    new_text = record["new_text"]
                    break
        episode["old_text"] = old_text
        episode["new_text"] = new_text
        episode["revision"] = (
            new.get("revision")
            if new.get("revision") is not None else old.get("revision"))
        episode["correction_episode"] = (
            new.get("correction_episode")
            if new.get("correction_episode") is not None
            else old.get("correction_episode"))
        if episode["category"] in ("mistake_correction", "correction_return"):
            if episode["category"] == "mistake_correction":
                episode["parent_goal_id"] = old.get("goal_id")
            else:
                episode["parent_goal_id"] = new.get("goal_id")

        phases = episode["_phases"]
        if "cancelled" in phases:
            episode["status"] = "cancelled"
        elif "degraded" in phases:
            episode["status"] = "degraded"
        elif "applied" in phases:
            episode["status"] = "applied"
        elif phases:
            episode["status"] = "pending"
        else:
            episode["status"] = "unknown"
        if episode["applied_ms"] is None:
            for event in episode["events"]:
                if event["type"] == "applied" and event["at_ms"] is not None:
                    episode["applied_ms"] = event["at_ms"]
                    episode["applied_time_source"] = event["time_source"]
                    break

        if episode["status"] in ("cancelled", "degraded"):
            continue
        # Prefer the exact load-request link on new records, then the first
        # measured window after the request.  A matching key alone is enough for
        # old packages; clock skew is handled with a small look-back.
        candidates = [segment for segment in effective
                      if segment["_key"] == (_instruction_identity_key(new))]
        chosen = None
        if episode["request_id"]:
            for segment in candidates:
                if episode["request_id"] in segment["load_request_ids"]:
                    chosen = segment
                    break
        if chosen is None and candidates:
            requested = episode["requested_ms"]
            if requested is not None:
                after = [segment for segment in candidates
                         if segment["start_ms"] >= requested - 1500]
                if after:
                    chosen = after[0]
                elif episode["status"] == "applied":
                    chosen = candidates[-1]
            elif episode["status"] == "applied":
                chosen = candidates[-1]
        if chosen is not None:
            episode["effective_ms"] = chosen["start_ms"]
            episode["effective_end_ms"] = chosen["end_ms"]
            episode["effective_time_source"] = "rtc_chunk_window"
            episode["effective_estimated"] = False
            episode["timing"] = "measured"
            episode["window_cycle"] = chosen["first_cycle"]
            if episode["cycle"] is None:
                episode["cycle"] = chosen["first_cycle"]
            if episode["status"] in ("pending", "unknown"):
                episode["status"] = "applied"
        if episode["status"] == "applied" and episode["effective_ms"] is None:
            episode["timing"] = "unknown"

        race = episode.get("_race")
        if race and isinstance(race.get("committed"), dict):
            committed_key = _instruction_identity_key(race["committed"])
            requested = episode["requested_ms"]
            old_windows = [window for window in windows
                           if window["key"] == committed_key]
            race_at = race.get("at_ms")
            chosen = None
            if race_at is not None:
                chosen = next(
                    (window for window in old_windows
                     if window["start_ms"] <= race_at <= window["end_ms"]),
                    None)
                if chosen is None:
                    chosen = next(
                        (window for window in old_windows
                         if window["start_ms"] >= race_at), None)
                if chosen is None:
                    chosen = next(
                        (window for window in reversed(old_windows)
                         if window["end_ms"] <= race_at), None)
            if chosen is None:
                chosen = next(
                    (window for window in old_windows
                     if requested is None or window["end_ms"] >= requested),
                    None)
            if chosen is not None:
                race["physical_ms"] = chosen["start_ms"]
                race["physical_end_ms"] = chosen["end_ms"]
                race["physical_time_source"] = "rtc_chunk_window"
            episode["race"] = {
                "committed": race["committed"],
                "desired": race["desired"],
                "at_ms": race.get("at_ms"),
                "time_source": race.get("time_source") or "unknown",
                "physical_ms": race.get("physical_ms"),
                "physical_end_ms": race.get("physical_end_ms"),
                "physical_time_source": race.get("physical_time_source"),
            }

    # Cautious duplicate collapse: same old/new identity and a known close
    # request time.  Distant A→B→A repeats are intentionally kept separate.
    collapsed = []
    for episode in episodes:
        duplicate = None
        for existing in collapsed:
            if (_instruction_identity_key(existing.get("old"))
                    != _instruction_identity_key(episode.get("old"))
                    or _instruction_identity_key(existing.get("new"))
                    != _instruction_identity_key(episode.get("new"))):
                continue
            left = existing.get("requested_ms")
            right = episode.get("requested_ms")
            if left is not None and right is not None and abs(left - right) <= 2000:
                duplicate = existing
                break
        if duplicate is None:
            collapsed.append(episode)
            continue
        duplicate["events"].extend(
            event for event in episode["events"]
            if (event["type"], event["at_ms"],
                _instruction_identity_key(event.get("old")),
                _instruction_identity_key(event.get("new")))
            not in {(e["type"], e["at_ms"],
                     _instruction_identity_key(e.get("old")),
                     _instruction_identity_key(e.get("new")))
                    for e in duplicate["events"]})
        duplicate["_phases"].update(episode["_phases"])
        for field in ("applied_ms", "applied_time_source", "effective_ms",
                      "effective_end_ms", "effective_time_source", "timing",
                      "window_cycle", "cycle", "request_id", "session_id",
                      "source_request_id", "reason", "source", "parent_goal_id"):
            if duplicate.get(field) is None and episode.get(field) is not None:
                duplicate[field] = episode[field]
        if episode.get("race") and not duplicate.get("race"):
            duplicate["race"] = episode["race"]
        if duplicate["status"] in ("unknown", "pending") \
                and episode["status"] in ("applied", "degraded", "cancelled"):
            duplicate["status"] = episode["status"]

    def _sort_key(episode):
        at = episode.get("effective_ms")
        if at is None:
            at = episode.get("requested_ms")
        return (at is None, at or 0, episode["_seq"])

    collapsed.sort(key=_sort_key)
    changes = []
    for index, episode in enumerate(collapsed):
        episode["index"] = index
        episode["id"] = f"instruction-change-{index + 1}"
        episode["events"].sort(
            key=lambda event: (event["at_ms"] is None, event["at_ms"] or 0))
        changes.append({
            key: value for key, value in episode.items()
            if not key.startswith("_")
        })
    for segment in effective:
        match = next(
            (change for change in changes
             if change.get("effective_ms") == segment["start_ms"]
             and _instruction_identity_key(change.get("new"))
             == segment["_key"]),
            None)
        segment["change_id"] = match["id"] if match else None
    for order, change in enumerate(changes):
        change["physical_order"] = order
    return changes, effective



# ---------------------------------------------------------------------------
# Actions 轨道
# ---------------------------------------------------------------------------


def _cycle_obs_frames(vla_events):
    """vla.log cycle 行 → {cycle: 观测 front 相机头戳}（帧身份绑定材料，2026-09）。

    动机（现场要求「与 VLA 模型执行的运动帧从底层上对应」）：模型段此前只有
    执行窗口（exec_first/last 墙钟）与 obs_age_s 一个标量，**帧本身没有身份**
    ——回看只能按墙钟近似摆位，答不出「这一拍模型看的是哪一帧」。motion_loop
    现在把观测三路头戳随 cycle 行落档（obs_front_ts_unix_ms），front 头戳正是
    录制样本的枢轴，于是「cycle 段 ↔ 录制样本/front 帧沿」可按同一 t_frame
    口径精确绑定（与 watcher 判定帧的 snap_ts/snap_md5 绑定同款）。

    同 cycle 多行（cycle_complete + 后续 final 汇总）取先见者；缺键（旧档）
    不登记——宁缺勿假，前端退 null。"""
    out = {}
    for ev in vla_events or []:
        if ev.get("phase") not in ("cycle_complete", "cycle_preempted"):
            continue
        cycle = _int_or_none(ev.get("cycle"))
        stamp = _int_or_none(ev.get("obs_front_ts_unix_ms"))
        if cycle is None or not stamp or cycle in out:
            continue
        out[cycle] = stamp
    return out


def vla_cycle_windows(vla_events, started_ms, rpc_events=None,
                      command_rows=None):
    """vla.log cycle 行 → 逐拍执行窗口，升序 [(start, end, cycle, timing)]。

    timing = "measured"（exec_first/last_unix_ms：motion 侧首/末条命令真正
    发出的墙钟，replay-alignment-audit.md F3.8）优先；旧档无此字段退推算
    "estimated"：elapsed_s 是运动环 monotonic 相对秒（循环起点 ≈
    run.started_at——实测偏差 <0.3s：run-987295c21913 cycle1 窗口起点
    0.26s vs 首帧画面运动 0.19s 像素审计，同拍内）。推算窗口 =
    [elapsed − exec, elapsed]：exec 优先 motion_ms；被抢占/收尾拍无
    motion_ms 时退 cycle_ms − capture_ms − infer_ms（执行段就藏在剩余部分
    里，近似可接受）。字段缺一认不得窗口的行（final 汇总帧等）跳过。

    实测修复（run-6afee5c1a4bf 确凿案例）：「已开始执行但被抢占」的拍
    （human_hold/takeover/correction 抢占）exec_first/last 恒 null，推算
    窗口比真实执行早收 ~1.7s（cycle 29 画到 166.8s，实际 chunk 执行到
    168.5s 抢占点）——用 robot_rpc 的抢占事件（真墙钟收尾）+ 轨迹点按
    source_chunk 首点（首条命令真墙钟）回填为 measured。配对按发生顺序，
    且要求指令名互验（vla.log detail == robot_rpc instruction）——数量对
    不上/指令对不上成一放行即整链失效，各自退估算（宁缺勿假）。"""
    windows = []
    if started_ms is None:
        return windows
    # Continuous RTC: the runtime emits one chunk_window event per chunk with
    # the controller's real first/last command walls.  Prefer it over the
    # cycle_complete estimated window (and over its null exec_first/last).
    measured_by_cycle = {}
    for ev in vla_events or []:
        if ev.get("phase") != "rtc_chunk_window":
            continue
        cycle = _int_or_none(ev.get("cycle"))
        first = _int_or_none(ev.get("exec_first_unix_ms"))
        last = _int_or_none(ev.get("exec_last_unix_ms"))
        if (cycle is None or first is None or last is None
                or first <= 0 or last < first
                or not (-86_400_000 <= first - started_ms <= 86_400_000)
                or last - first > 86_400_000):
            continue
        measured_by_cycle[cycle] = (first, last)
    # A soft instruction change can interrupt the foreground cadence after
    # a chunk physically loaded, before cycle_complete is written. Runtime
    # windows stand on their own; requiring that bookkeeping row drops real
    # motion from replay (50 loaded chunks appeared as 49).
    windows.extend((first, last, cycle, "measured")
                   for cycle, (first, last) in measured_by_cycle.items())
    repaired = _preempted_cycle_spans(vla_events, rpc_events, command_rows)
    for ev in vla_events or []:
        if ev.get("phase") not in ("cycle_complete", "cycle_preempted"):
            continue
        cycle = _int_or_none(ev.get("cycle"))
        if cycle is None:
            continue
        if cycle in measured_by_cycle:
            continue  # The authoritative window was already included once.
        exec_first = _int_or_none(ev.get("exec_first_unix_ms"))
        exec_last = _int_or_none(ev.get("exec_last_unix_ms"))
        # 只认可信的绝对毫秒：正数、末条不早于首条、首条不早于 run 起点一天
        # 以上、单次窗口小于一天。现场见过运动侧把 first/last 写成负值
        # （-<run.started_at>）的坏档——负数/离谱值一律弃用退回推算，否则
        # 时间轴上会画出负宽/越界的块。
        plausible = (exec_first is not None and exec_last is not None
                     and exec_first > 0
                     and exec_last >= exec_first
                     and -86_400_000 <= exec_first - started_ms <= 86_400_000
                     and exec_last - exec_first <= 86_400_000)
        if plausible:
            windows.append((exec_first, exec_last, cycle, "measured"))
            continue
        span = (repaired.get(cycle)
                if ev.get("phase") == "cycle_preempted" else None)
        if span is not None:
            windows.append((span[0], span[1], cycle, "measured"))
            continue
        elapsed = _float_or_none(ev.get("elapsed_s"))
        cycle_ms = _float_or_none(ev.get("cycle_ms"))
        if elapsed is None or cycle_ms is None:
            continue
        motion = _float_or_none(ev.get("motion_ms"))
        if motion is None:
            motion = cycle_ms \
                - (_float_or_none(ev.get("capture_ms")) or 0.0) \
                - (_float_or_none(ev.get("infer_ms")) or 0.0)
        end_abs = started_ms + int(round(elapsed * 1000.0))
        start_abs = max(started_ms, end_abs - int(round(max(0.0, motion))))
        windows.append((start_abs, end_abs, cycle, "estimated"))
    windows.sort(key=lambda win: win[0])
    return windows


def _motion_moving_times(points, *, start_ms=None, end_ms=None):
    """运动点列 → 「机械臂真的在动」的样本时刻（升序，绝对墙钟毫秒）。

    只在「执行窗口只能估算」时用作起点/收尾的对齐锚：相邻样本双臂末端位移
    之和 / Δt > 2cm/s 记为该时刻在动；裁进 [start_ms, end_ms]。无点/坏数据 → []。
    """
    rows = sorted((point for point in points or []
                   if point.get("src") != "branch"
                   and isinstance(point.get("at_ms"), (int, float))),
                  key=lambda point: point["at_ms"])
    times = []
    for prev, cur in zip(rows, rows[1:]):
        dt = (cur["at_ms"] - prev["at_ms"]) / 1000.0
        if dt <= 0:
            continue
        try:
            moved = (math.dist(cur["left_xyz"], prev["left_xyz"])
                     + math.dist(cur["right_xyz"], prev["right_xyz"]))
        except (KeyError, TypeError):
            continue
        if moved / dt <= 0.02:
            continue
        stamp = cur["at_ms"]
        if start_ms is not None and stamp < start_ms:
            continue
        if end_ms is not None and stamp > end_ms:
            continue
        times.append(stamp)
    return times


def _first_motion_at_or_after(times, lower, upper):
    """[lower, upper] 内第一个实测运动时刻；没有 → None。"""
    for stamp in times:
        if stamp < lower:
            continue
        return stamp if stamp <= upper else None
    return None


def _model_service_url(value):
    """Publish the connection address without userinfo, queries or fragments."""
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("ws", "wss", "http", "https") or not parsed.hostname:
            return None
    except ValueError:
        return None
    return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))


def _inference_service_urls(rpc_events):
    return {ev["request_id"]: _model_service_url(ev.get("uri"))
            for ev in rpc_events or []
            if ev.get("event") == "vla_inference" and ev.get("request_id")}


def _chunk_service_urls(vla_events, inference_urls):
    """Resolve each executed cycle from its own inference or recorded URI."""
    handoffs = {ev["request_id"]: ev.get("inference_request_id")
                for ev in vla_events or []
                if ev.get("phase") == "rtc_stream_handoff" and ev.get("request_id")}
    urls = {}
    for ev in vla_events or []:
        if ev.get("phase") not in ("cycle_complete", "cycle_preempted"):
            continue
        cycle = _int_or_none(ev.get("cycle"))
        uri = (inference_urls.get(ev.get("inference_request_id"))
               or _model_service_url(ev.get("vla_uri")))
        if cycle is not None and uri:
            urls[cycle] = uri
    for ev in vla_events or []:
        if ev.get("phase") != "rtc_chunk_window":
            continue
        cycle = _int_or_none(ev.get("cycle"))
        request = ev.get("inference_request_id") or handoffs.get(ev.get("load_request_id"))
        uri = inference_urls.get(request) or _model_service_url(ev.get("vla_uri"))
        if cycle is not None and uri:
            urls[cycle] = uri
    return urls


def _failed_attempt_windows(vla_events, rpc_events):
    """失败/中止的模型执行尝试 → [(start_ms, end_ms, cycle, error, inference_request_id)]。

    vla.log 的 phase=cycle_failed 只有错误与重试信息、没有窗口字段；但
    robot_rpc 有真墙钟：同一 request_id 的 vla_execute_start →
    vla_execute_error。两条序列按「错误原文」互验、按发生顺序配对，任一处
    对不上就整链放弃（宁缺勿假）；没有 rpc 日志（老档）→ []。

    为什么要出块：失败那拍物理上真的动了（例如被 joint velocity guard 中止），
    波形/画面里看得见；回放运动轨若只画成功的 cycle_complete，就会呈现
    「波形动了、运动轨空白、cycle 1 来得很晚」的错觉。"""
    failures = [ev for ev in vla_events or [] if ev.get("phase") == "cycle_failed"]
    starts = {}
    for ev in rpc_events or []:
        if ev.get("event") != "vla_execute_start":
            continue
        request_id = ev.get("request_id")
        stamp = _int_or_none(ev.get("timestamp_unix_ms"))
        if request_id and stamp:
            starts[request_id] = (stamp, ev.get("vla_request_id"))
    errors = [ev for ev in rpc_events or []
              if ev.get("event") == "vla_execute_error"
              and _int_or_none(ev.get("timestamp_unix_ms"))]
    if not failures or not errors:
        return []
    out = []
    for failed, rpc in zip(failures, errors):
        error = str(failed.get("error") or rpc.get("error") or "")
        rpc_error = str(rpc.get("error") or "")
        if failed.get("error") and rpc_error and error != rpc_error:
            break
        start, inference_request = starts.get(rpc.get("request_id"), (None, None))
        end = _int_or_none(rpc.get("timestamp_unix_ms"))
        if start is None or end is None or end <= start:
            break
        out.append((start, end, _int_or_none(failed.get("cycle")), error,
                    rpc.get("vla_request_id") or inference_request))
    return out


def _preempted_cycle_spans(vla_events, rpc_events, command_rows):
    """「已开始执行但被抢占」的 cycle → 实测执行窗口 {cycle: (首命令, 抢占时刻)}。

    两个时间序序列一一对应才回填（顺序即语义，各自单调发生）：
    - vla.log 里 phase=cycle_preempted 且 execution_started=true 的拍；
    - robot_rpc 里 execution_started=true 的 vla_action_chunk_preempted。
    逐对要求指令名一致（detail == instruction）；任何一对对不上 → 该对
    起全部放弃（退估算），绝不错配。起点的 chunk 首条命令墙钟来自轨迹点
    source_chunk 分组；chunk 无轨迹点 → 该对同样放弃。"""
    # chunk → 首条命令墙钟（timestamp=指令离手真墙钟）。
    first_cmd = {}
    for row in command_rows or []:
        if row.get("event") != "point":
            continue
        ts = _int_or_none(row.get("timestamp_unix_ms"))
        chunk = row.get("source_chunk")
        if ts and chunk and (chunk not in first_cmd or ts < first_cmd[chunk]):
            first_cmd[chunk] = ts
    cycles = [ev for ev in vla_events or []
              if ev.get("phase") == "cycle_preempted"
              and ev.get("execution_started")]
    preempts = [ev for ev in rpc_events or []
                if ev.get("event") == "vla_action_chunk_preempted"
                and ev.get("execution_started")
                and _int_or_none(ev.get("timestamp_unix_ms"))]
    out = {}
    for cyc, pre in zip(cycles, preempts):
        cycle = _int_or_none(cyc.get("cycle"))
        if cycle is None or cyc.get("detail") != pre.get("instruction"):
            break
        start = first_cmd.get(pre.get("request_id"))
        if start is None:
            break
        end = _int_or_none(pre.get("timestamp_unix_ms"))
        if end is not None and end > start:
            out[cycle] = (start, end)
    return out


def _clip_windows_out(windows, spans):
    """窗口逐个剪掉 spans 覆盖的部分（takeover 人工段）。剪空丢弃；同源
    cycle 号的残片保留拍号——cycle 分块呈现下同一拍的两块残片各成一块，
    分居接管段两侧,如实呈现「这拍被接管剪开过」。"""
    out = []
    for start, end, cycle, timing in windows:
        parts = [(start, end)]
        for span_start, span_end in spans:
            nxt = []
            for part_start, part_end in parts:
                if span_end <= part_start or span_start >= part_end:
                    nxt.append((part_start, part_end))
                    continue
                if span_start > part_start:
                    nxt.append((part_start, span_start))
                if span_end < part_end:
                    nxt.append((span_end, part_end))
            parts = nxt
        for part_start, part_end in parts:
            if part_start < part_end:
                out.append((part_start, part_end, cycle, timing))
    return out


def vla_cycle_stats(vla_events):
    """vla.log → (cycle_complete 总条数, final cycles)。

    cycle 行的 elapsed_s 是 monotonic 时钟（无墙钟），只能数条数不能定位时刻；
    final 帧的 cycles 是权威总拍数（末拍编号），非 final 行数作交叉/兜底。"""
    total, final_cycles = 0, None
    for ev in vla_events or []:
        # 落盘键是 phase（motion_loop.log 的统一形状，与 vla_status/启动探测
        # 等所有读方同款）；读 "event" 会一行都匹配不上、真实 run 恒 (0, None)。
        if ev.get("phase") != "cycle_complete":
            continue
        if ev.get("final"):
            value = _int_or_none(ev.get("cycles"))
            if value is not None:
                final_cycles = value
        else:
            total += 1
    return total, final_cycles


def aggregate_takeover_sessions(events, ended_ms):
    """takeover.jsonl → 会话列表（按 session_id 聚合，按 start 排序）。

    无 session_id 的高频 takeover_replay_axis 行先攒起来，会话区间成形后按时间
    归位：优先落包络区间内的会话；越界几百毫秒的时钟毛刺归给最近一个已开头的
    会话；整个 run 都对不上则丢弃（理论不该发生——axis 行只在回放会话中产生）。
    """
    sessions = {}
    order = []
    axis_rows = []
    for ev in events or []:
        name = ev.get("event")
        ts = _int_or_none(ev.get("timestamp_unix_ms"))
        if name == "takeover_replay_axis":
            if ts is not None:
                axis_rows.append((ts, ev))
            continue
        session_id = ev.get("session_id")
        if not session_id:
            continue
        session = sessions.get(session_id)
        if session is None:
            session = sessions[session_id] = {
                "session_id": session_id, "source": None, "requested_ms": None,
                "first_ms": ts, "active_ms": None, "handoff_ms": None,
                "reason": None, "reason_ms": None, "confirmed_ms": None,
                "cursor_index": None,
                "end_ms": None, "result": None, "stage": None, "error": None,
                "trajectory": None, "axis": [], "pressed_ms": None,
                "samples": None, "sample_total": 0,
                # 本会话的**性质**（决定 [受理, 交权] 是不是「人工处理」阶段）：
                # awaiting_reason = 接管受理事件自报「理由必填扣门中」（直接接管
                # 恒 false）；reason_required = 本 run 接管理由必填配置真值；
                # replay = 走的是 takeover_replay_entered（接管回放调整）。
                # 旧档（事件无这些键）→ None，读侧退「有理由提交记录」判据。
                "awaiting_reason": None, "reason_required": None,
                "replay": False,
            }
            order.append(session_id)
        if name in TAKEOVER_START_EVENTS:
            if session["requested_ms"] is None:
                # F5.2: 事件内显式钟优先（requested_at_unix_ms=受理时刻、
                # pressed_at_unix_ms=实体键 header.stamp），旧档退写盘 ts。
                session["requested_ms"] = (
                    _int_or_none(ev.get("requested_at_unix_ms")) or ts)
                session["source"] = ev.get("source")
                session["pressed_ms"] = _int_or_none(
                    ev.get("pressed_at_unix_ms"))
                # 阶段判据（2026-09 现场指正）：直接接管（理由必填关 + 未开
                # 接管回放）根本没有人工处理阶段——受理→交权之间只剩运动环
                # 收手与厂商遥操拉起的机械空档。这两个自报字段是唯一真值，
                # 事件里没有（旧档）才退回「有没有理由提交记录」。
                session["replay"] = name == "takeover_replay_entered"
                if ev.get("awaiting_reason") is not None:
                    session["awaiting_reason"] = bool(ev.get("awaiting_reason"))
                if ev.get("reason_required") is not None:
                    session["reason_required"] = bool(ev.get("reason_required"))
        elif name == "takeover_active" and session["active_ms"] is None:
            session["active_ms"] = ts
            session["handoff_ms"] = _float_or_none(ev.get("handoff_duration_ms"))
        elif name == "takeover_reason_submitted" and session["reason"] is None:
            session["reason"] = ev.get("reason")
            # 理由提交墙钟（F14）：modal（理由必填+非并行）流程的正确次序是
            # 「等理由（人工处理）→ 提交 → 回放调整 → 确认 → 交权遥操」——
            # 时间线上把「等弹窗理由」从「回放调整」里拆出来就靠这一刻。
            session["reason_ms"] = ts
        elif name == "takeover_replay_confirmed" and session["confirmed_ms"] is None:
            session["confirmed_ms"] = ts
            session["cursor_index"] = _float_or_none(ev.get("cursor_index"))
        elif name == "trajectory_summary":
            session["trajectory"] = ev.get("trajectory")
        elif name in TAKEOVER_TERMINAL_EVENTS and session["end_ms"] is None:
            # F5.2: 段终点优先遥操物理停止钟 teleop_stopped_at_unix_ms（早于
            # 事件落盘——中间还有 trajectory 收尾），旧档退写盘 ts。
            session["end_ms"] = (
                _int_or_none(ev.get("teleop_stopped_at_unix_ms")) or ts)
            session["result"] = name
            session["stage"] = ev.get("stage")
            session["error"] = ev.get("error")

    result = []
    for session_id in order:
        session = sessions[session_id]
        # start = requested ?? 会话内最早事件（防御缺 requested 记帐的残档）；
        # end = 终局事件 ?? ended（无终局=run 结束截断或仍在接管）。
        start = session["requested_ms"]
        if start is None:
            start = session["first_ms"]
        end = session["end_ms"]
        if end is None:
            end = ended_ms if ended_ms is not None else start
        session["start_ms"], session["end_ms"] = start, end
        result.append(session)
    result.sort(key=lambda session: (session["start_ms"], session["session_id"]))

    for ts, ev in axis_rows:
        host = None
        for session in result:
            if session["start_ms"] <= ts <= session["end_ms"]:
                host = session
                break
        if host is None:
            preceding = [s for s in result if s["start_ms"] <= ts]
            if preceding:
                host = preceding[-1]
        if host is not None:
            host["axis"].append((ts, ev))
    for session in result:
        session["axis"].sort(key=lambda pair: pair[0])
    return result


# F5.1: takeover_samples 每会话点级上限——10Hz 采样 × 数分钟会话全量进 wire 会
# 把契约撑到几千点；240 点（≈每 12 帧抽 1）够画路径缩略与逐点对齐，全量仍在
# 包内 takeover_trajectory.jsonl 里。
_TAKEOVER_SAMPLE_CAP = 240


def _takeover_sample_point(row):
    """state_sample 行 → 轻量 wire 点（ts + 双臂 xyz/夹爪；关节全量留包内）。"""
    left = row.get("left") if isinstance(row.get("left"), dict) else {}
    right = row.get("right") if isinstance(row.get("right"), dict) else {}

    def xyz(arm):
        pose = arm.get("end_pose")
        if isinstance(pose, list) and len(pose) >= 3:
            try:
                return [round(float(pose[i]), 6) for i in range(3)]
            except (TypeError, ValueError):
                return None
        return None

    def grip(arm):
        try:
            value = float(arm.get("gripper"))
        except (TypeError, ValueError):
            return None
        return round(value, 6)

    return {
        "at_ms": _int_or_none(row.get("timestamp_unix_ms")),
        "robot_ts_ms": _int_or_none(row.get("robot_timestamp_unix_ms")),
        "left_xyz": xyz(left), "right_xyz": xyz(right),
        "left_gripper": grip(left), "right_gripper": grip(right),
    }


def attach_takeover_samples(sessions, trajectory_rows, cap=_TAKEOVER_SAMPLE_CAP):
    """takeover_trajectory.jsonl 的 state_sample 点级数据按 session_id 归位到
    会话（F5.1）。每会话抽样降密到 ≤cap 点（均匀步进取首尾），sample_total 记
    全量数；无匹配会话的行只计数不丢档（包内原文件仍在）。"""
    by_session = {}
    for row in trajectory_rows or []:
        if row.get("event") != "state_sample":
            continue
        session_id = row.get("session_id")
        ts = _int_or_none(row.get("timestamp_unix_ms"))
        if not session_id or ts is None:
            continue
        by_session.setdefault(str(session_id), []).append(row)
    matched = 0
    for session in sessions or []:
        rows = by_session.pop(session.get("session_id"), None)
        if not rows:
            continue
        rows.sort(key=lambda r: _int_or_none(r.get("timestamp_unix_ms")) or 0)
        session["sample_total"] = len(rows)
        matched += len(rows)
        stride = max(1, -(-len(rows) // max(1, cap)))  # ceil
        picked = rows[::stride]
        if picked[-1] is not rows[-1]:
            # 末点必在（会话收尾姿态）；末点补位时挤掉一个抽样点，严守 ≤cap
            # （480 行 cap=240 → stride 2 抽满 240 + 末点 = 241 的越界形态）。
            if len(picked) >= max(1, cap):
                picked = picked[:-1]
            picked.append(rows[-1])
        session["samples"] = [_takeover_sample_point(r) for r in picked]
    if by_session:
        orphan = sum(len(rows) for rows in by_session.values())
        matched += orphan  # 无会话可归位的行：计数进 total，点不进 wire
    return matched


# 语音轨 audio_file 的文件名白名单（契约绝不带穿越串；与 recordings 的
# _AUDIO_FILE_RE 同形——构建侧与读侧各持一份静态声明，互不 import）。
_AUDIO_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}\.(wav|webm|ogg|opus|mp3|m4a)$")


def _wire_audio_file(value):
    """asr_used.audio_file / run.json takeover audio 名 → 契约统一形态
    audio/<basename>。只接受裸文件名或 audio/<裸文件名> 两种形态；带
    其它路径段（含 ../ 穿越企图）一律 None，绝不剥前缀洗白。"""
    name = str(value or "").strip()
    if not name:
        return None
    if name.startswith("audio/"):
        base = name[len("audio/"):]
    elif "/" in name or "\\" in name:
        return None
    else:
        base = name
    if not _AUDIO_NAME_RE.fullmatch(base):
        return None
    return f"audio/{base}"


# 重复收尾 marker 吸收窗（F5.3 增补，2026-09-12 实测）：同一句话被打了两组
# begin/end——浏览器双标签页同开平台、弹窗卸载重挂载等都会让两个语音会话并
# 存于同一 run，各录一份、各打一组 marker（begin 配对时按 min 归并）。多出来
# 的尾随 end 与真窗尾相距数秒内，不再是「begin 丢失」的独立事件——照单画零
# 宽点段，回放语音轨每条语音就会多出一条没有任何信息的「小尾巴」。吸收窗内
# 的孤 end 按重复打点吸收不产窗；窗外的仍按孤儿 end 产零宽点段保事件可见
# （30s 上限——第二个会话由服务端 VAD 起步静音收尾的时滞也远够得着）。
_DUP_END_MERGE_MS = 30_000


def build_voice_track(asr_markers, asr_used, started_ms, ended_ms,
                      takeover_reasons=None):
    """asr_markers.jsonl + asr_used.jsonl + 接管理由档案 → 语音轨数据层（F5.3）。

    - window：录音窗口段（begin→end 配对，server 墙钟；未闭合窗口开到下一
      事件/轨道终点；距上一闭合窗尾 _DUP_END_MERGE_MS 内的孤 end 按双会话
      重复打点吸收，不产零宽假窗）；
    - asr：识别文本点（/asr* 透传台账：文本、language、往返耗时）——留存的
      原始录音随条目带 audio_file（包内 audio/ 相对名，旧档无 = null）；
    - audio：接管理由录音点（run.json takeover_reasons[] 里带 audio 的条目，
      提交时刻为点）。
    提交点（correction/接管理由）在既有轨道里，前端并排渲染时三者时差即可摊开
    「说话→识别→提交」的滞后。旧包无这些档 → 空轨（一等退路，不是错误）。"""
    items = []
    begin_ms = None
    # 先按 server 墙钟排序再配对：jsonl 追加序在多请求并发下可能与时间序交错
    # （相邻 run 的 begin/end 交叠），配对只认时间序才不会错窗。
    marker_rows = []
    for row in asr_markers or []:
        ts = _int_or_none(row.get("timestamp_unix_ms"))
        if ts is not None:
            marker_rows.append((ts, row))
    marker_rows.sort(key=lambda pair: pair[0])
    for ts, row in marker_rows:
        phase = row.get("phase")
        if phase == "begin":
            begin_ms = ts if begin_ms is None else min(begin_ms, ts)
        elif phase == "end":
            if begin_ms is not None:
                items.append({"kind": "window", "start_ms": begin_ms,
                              "end_ms": ts})
                begin_ms = None
            elif items and ts - items[-1]["end_ms"] <= _DUP_END_MERGE_MS:
                # 重复打点吸收：双会话并存于同一 run 会给同一句话各打一组
                # marker，多出来的尾随 end 不再产零宽假窗（语音轨「小尾巴」）。
                continue
            else:
                # 只有 end（开录早于平台起档/掉 begin）：画零宽点段保事件可见。
                items.append({"kind": "window", "start_ms": ts, "end_ms": ts})
    if begin_ms is not None:
        # 未闭合窗开到轨道终点；ended 早于 begin（marker 跨代晚到/时钟回拨）时
        # 钳成零宽点段——与上面「只有 end」的兜底同形，不产 start>end 倒挂窗。
        close_ms = begin_ms if ended_ms is None else max(begin_ms, ended_ms)
        items.append({"kind": "window", "start_ms": begin_ms,
                      "end_ms": close_ms})
    for row in asr_used or []:
        ts = _int_or_none(row.get("timestamp_unix_ms"))
        if ts is None:
            continue
        items.append({
            "kind": "asr", "at_ms": ts,
            "text": row.get("text"), "language": row.get("language"),
            "ok": bool(row.get("ok")), "path": row.get("path"),
            "duration_ms": _int_or_none(row.get("duration_ms")),
            "audio_bytes": _int_or_none(row.get("audio_bytes")),
            # 留存原始录音的包内相对名（audio/xxx.wav；旧档无此键 → null）。
            "audio_file": _wire_audio_file(row.get("audio_file")),
            "retained": bool(row.get("retained")),
        })
    # 接管理由点：run.json takeover_reasons[]（F5.3 起每条 append）——语音
    # 提交的条目带留存款内音频（audio_file），纯文字提交的只有文本。此前只收
    # 带 audio 的条目：打字提交的理由从回看里凭空消失（现场反馈）。只要有提交
    # 时刻就产点，音频可空（前端按「接管理由」呈现，有音频才给播放）。
    # 最早的单条老档只有 takeover_reason_latest，由调用侧归一成同形列表传入。
    for row in takeover_reasons or []:
        if not isinstance(row, dict):
            continue
        ts = _int_or_none(row.get("timestamp_unix_ms"))
        text = row.get("text") or None
        wire_audio = _wire_audio_file(row.get("audio"))
        # 时刻缺失 → 时间轴上无处落点（废行）；文本与音频全空同样无可呈现。
        if ts is None or (text is None and wire_audio is None):
            continue
        items.append({
            "kind": "audio", "at_ms": ts,
            "audio_file": wire_audio,
            "text": text,
        })
    items.sort(key=lambda item: (item.get("start_ms", item.get("at_ms")) or 0,
                                 item.get("at_ms") or 0))
    return items


# ---------------------------------------------------------------------------
# Mails 轨道（F12）
# ---------------------------------------------------------------------------

# event → 类别。类别说「这是什么邮件」，等级（level）说「该不该打扰大脑」——
# 两级信息正交，前端各给一维视觉编码（类别定色相/形状，等级定深浅/描边）。
MAIL_CATEGORY_BY_EVENT = {
    "task_result": "result",
    "task_step": "step",
    "progress": "progress",
    "monitor_alert": "alert",
    "long_memory_update": "memory",
}

#: 投递事实的词表与稳定序（同一封邮件可有多条：主通道落 spool + 抄送自留 +
#: 节点信箱投递）。node_in 只由直播收发件箱（mail_view.py）产出——回放包的
#: 数据源里没有「外部投递给本机」这一路，词表先在这里登记以免两侧各说各话。
MAIL_DELIVERIES = ("primary", "cc_self", "node_in")


def default_mail_level(event, tier):
    """事件类型 → 缺省注意力等级（与 XR-Agent mail.ts `defaultLevel` 同一份映射）。

    发送方在信封里显式声明 `level` 时以声明为准——Monitor 的阶段汇报刻意把
    `progress/tier=mid` 从推导档 2 降到 3（常态上下文件，不打扰大脑）就是这种
    情形：derivation 只是「发送方没说」时的兜底。`monitor_alert` 按协议自带
    `level=1`，走不到这里的兜底档。"""
    if event == "task_result":
        return 1
    if event == "task_step":
        return 2
    if event == "progress":
        return 2 if tier == "mid" else 3
    return 3


def mail_level(ev):
    """信封的有效等级 (level, 是否发送方显式声明)。"""
    declared = ev.get("level")
    if isinstance(declared, bool) or declared not in (1, 2, 3):
        return default_mail_level(ev.get("event"), ev.get("tier")), False
    return int(declared), True


def _mail_belongs_to_run(ev, task_id):
    """outbox 切片是本机全局 outbox 的字节切片，混着其它 run 的邮件：本 run 的
    任一关联键（task_id/correlation_id/thread_id/in_reply_to）命中才收。Mailer
    的 thread 推导保证回复件至少 `thread_id` 指向本 run 的请求 message_id。"""
    if not task_id:
        return True
    for key in ("task_id", "correlation_id", "thread_id", "in_reply_to"):
        value = ev.get(key)
        if isinstance(value, str) and value.strip() == task_id:
            return True
    return False


def _mail_cc_entries(value):
    """信封 cc 原样收敛成 [{"name","address"}]（坏条目整条丢弃——与 _normalize_cc
    同口径；这里面对的是落盘/跨进程字节，不是同进程的类型化入参）。"""
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    entries = []
    for item in value:
        if isinstance(item, str):
            address = item.strip()
            if address:
                entries.append({"name": address, "address": address})
            continue
        if not isinstance(item, dict):
            continue
        address = str(item.get("address") or "").strip()
        if not address:
            continue
        entries.append({"name": str(item.get("name") or "").strip() or address,
                        "address": address})
    return entries


def _mail_digest(ev):
    """列表用一行摘要：按事件取最有信息量的正文键（详情面板仍展示完整原件）。"""
    if ev.get("event") == "task_step":
        step = _int_or_none(ev.get("completed_step"))
        done = str(ev.get("completed_instruction") or "").strip()
        nxt = str(ev.get("next_instruction") or "").strip()
        head = f"步 {step} 完成：{done}" if step else f"步完成：{done}"
        return f"{head} → 下一步：{nxt}" if nxt else head
    for key in ("summary", "report", "status", "reason"):
        value = ev.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return str(ev.get("subject") or "").strip()


def _mail_node(ev, message_id, direction=None):
    """完整信封 → 轨道节点（时间戳或 message_id 缺失的件不收：没有时间帧的邮件
    在时间轴上无处安放，也没有可归并的身份）。

    direction 缺省按信封的 from 推导（回放视角：``cerebellum:*`` 是本机发出，
    其余是收到）；**直播收发件箱**（mail_view.py）按件所在的那条投递路径显式
    指定——自留信箱里的件 from 仍是 ``cerebellum:*``，但它在收件箱里，靠发件人
    猜方向会把它错标成发出。"""
    ts = _int_or_none(ev.get("ts_unix_ms"))
    if ts is None:
        return None
    event = str(ev.get("event") or "").strip() or "message"
    level, declared = mail_level(ev)
    sender = str(ev.get("from") or "")
    return {
        "at_ms": ts,
        "message_id": message_id,
        "thread_id": ev.get("thread_id") if isinstance(ev.get("thread_id"), str) else None,
        "in_reply_to": ev.get("in_reply_to") if isinstance(ev.get("in_reply_to"), str) else None,
        "correlation_id": (ev.get("correlation_id")
                           if isinstance(ev.get("correlation_id"), str) else None),
        "event": event,
        "category": MAIL_CATEGORY_BY_EVENT.get(event, "other"),
        "level": level,
        "level_declared": declared,
        # 本机的角色决定收发：小脑 replay 里 `cerebellum:*` 是发出，其余是收到。
        # 调用侧给了 direction 就以它为准（直播收发两箱按投递路径定方向）。
        "direction": direction or ("out" if sender.startswith("cerebellum:") else "in"),
        "deliveries": [],
        "from": sender,
        "from_name": ev.get("from_name") if isinstance(ev.get("from_name"), str) else None,
        "to": str(ev.get("to") or ""),
        "to_name": ev.get("to_name") if isinstance(ev.get("to_name"), str) else None,
        "cc": _mail_cc_entries(ev.get("cc")),
        "subject": str(ev.get("subject") or ""),
        "digest": _mail_digest(ev),
        # 完整信封原件：详情面板按真实邮件形态展示（收件人/抄送/正文/线程头）。
        "mail": ev,
    }


def build_mail_track(mail_events, self_inbox_events, task_id):
    """outbox 切片 + run 自留信箱 → Mails 轨道数据层（F12）。

    一封邮件 = 一个节点：两源按 `message_id` 归并投递事实（同一封的主发与抄送
    自留合成一点，`deliveries` 记各自发生了什么），节点按时间序排列。

    - **primary**：信封出现在 outbox 切片里 = 主通道已 spool（可观测底账，
      Mailer 每次都写）。
    - **cc_self**：信封出现在 run 自留信箱（`<run>/monitor_inbox.jsonl`）里 =
      本机作为被抄送方收到（Monitor 抄送自己给 watcher 组织判定上下文的那条链）。
    - 旧包/无监视 run 两源皆空 → 空轨（一等退路，不是错误）。
    """
    nodes = {}
    order = []
    for ev in mail_events or []:
        if not isinstance(ev, dict) or not _mail_belongs_to_run(ev, task_id):
            continue
        message_id = ev.get("message_id")
        if not isinstance(message_id, str) or not message_id.strip():
            continue
        message_id = message_id.strip()
        node = nodes.get(message_id)
        if node is None:
            node = _mail_node(ev, message_id)
            if node is None:
                continue
            nodes[message_id] = node
            order.append(message_id)
        if "primary" not in node["deliveries"]:
            node["deliveries"].append("primary")
    for ev in self_inbox_events or []:
        if not isinstance(ev, dict):
            continue
        message_id = ev.get("message_id")
        if not isinstance(message_id, str) or not message_id.strip():
            continue
        message_id = message_id.strip()
        node = nodes.get(message_id)
        if node is None:
            node = _mail_node(ev, message_id)
            if node is None:
                continue
            nodes[message_id] = node
            order.append(message_id)
        if "cc_self" not in node["deliveries"]:
            node["deliveries"].append("cc_self")
    items = [nodes[message_id] for message_id in order]
    for node in items:
        node["deliveries"].sort(key=MAIL_DELIVERIES.index)
    items.sort(key=lambda node: (node["at_ms"], node["message_id"]))
    return items


# 运动波形轨（F7）wire 上限：point 级全量（VLA 指令节拍 × 数分钟）进 wire 会把
# 契约撑到几万点；1500 点均匀抽样够画全幅波形与逐点对齐，全量仍在包内
# trajectory.jsonl / takeover_trajectory.jsonl 里。
_MOTION_POINT_CAP = 1500


def _pose_xyz(pose):
    """位姿列表（≥3 元，xyz + 四元数）→ xyz 三元组；畸形 → None。"""
    if isinstance(pose, (list, tuple)) and len(pose) >= 3:
        try:
            return [round(float(pose[i]), 6) for i in range(3)]
        except (TypeError, ValueError):
            return None
    return None


def _pose7(pose):
    """保留末端 xyz + xyzw 四元数，供带 TCP 偏移的相机投影使用。"""
    if not isinstance(pose, (list, tuple)) or len(pose) < 7:
        return None
    try:
        values = [float(pose[i]) for i in range(7)]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in values):
        return None
    if sum(v * v for v in values[3:]) < 1e-12:
        return None
    return [round(v, 6) for v in values]


def _collect_motion_points(command_rows, takeover_rows, measured_rows=None):
    """模型指令轨迹 + 人工段实测状态 → 全量运动波形点列（时间序）。

    数据源（都是包内档，读取在 recordings._recording_timeline）：
    - trajectory.jsonl 的 point 行：模型段每条真实下发的指令（left/right_pose
      = 末端位姿 xyz+四元数，timestamp_unix_ms = 指令离手墙钟）；timestamp 为
      0（F3.5 前的老款无钟点）进不了时间轴坐标系，丢弃。
    - takeover_trajectory.jsonl 的 state_sample 行：人工段 10Hz 实测状态
      （left/right.end_pose xyz）。
    - measured_trajectory.jsonl：分离式 System0 录制导出的全程实测状态；仅在
      没有 command trajectory 时作为整条轨迹使用，避免指令/实测重复叠画。
    两侧按 at_ms 合并排序（接管期间模型停摆，两源天然错峰）。branch_point
    随行保留（F8：呈现层画虚线侧枝；空闲区间推导自行剔除）。
    """
    command_points = []
    for row in command_rows or []:
        event = row.get("event")
        if event not in ("point", "branch_point"):
            continue
        ts = _int_or_none(row.get("timestamp_unix_ms"))
        if not ts:
            continue
        left = _pose_xyz(row.get("left_pose"))
        right = _pose_xyz(row.get("right_pose"))
        if left is None and right is None:
            continue
        # F8：branch_point = 回滚分叉被放弃侧枝的指令点（物理发过、决策
        # 作废）——进波形但以 src=branch 区分呈现（前端虚线）。
        command_points.append({"at_ms": ts,
                               "src": "model" if event == "point" else "branch",
                               "left_xyz": left, "right_xyz": right,
                               "left_pose": _pose7(row.get("left_pose")),
                               "right_pose": _pose7(row.get("right_pose"))})
    measured_points = []
    for row in measured_rows or []:
        ts = _int_or_none(row.get("timestamp_unix_ms"))
        if ts is None:
            continue
        left_pose = _pose7(row.get("left_pose"))
        right_pose = _pose7(row.get("right_pose"))
        left = _pose_xyz(left_pose)
        right = _pose_xyz(right_pose)
        if left is None and right is None:
            continue
        measured_points.append({"at_ms": ts, "src": "measured",
                                "left_xyz": left, "right_xyz": right,
                                "left_pose": left_pose,
                                "right_pose": right_pose})
    # Command truth remains authoritative when present. A split adapter has no
    # in-process command log, so its synchronized System0 recording becomes the
    # whole measured path (which already includes any manual intervals).
    if not command_points and measured_points:
        measured_points.sort(key=lambda point: point["at_ms"])
        return measured_points
    points = command_points
    for row in takeover_rows or []:
        if row.get("event") != "state_sample":
            continue
        ts = _int_or_none(row.get("timestamp_unix_ms"))
        if ts is None:
            continue
        left = row.get("left") if isinstance(row.get("left"), dict) else {}
        right = row.get("right") if isinstance(row.get("right"), dict) else {}
        l_xyz = _pose_xyz(left.get("end_pose"))
        r_xyz = _pose_xyz(right.get("end_pose"))
        if l_xyz is None and r_xyz is None:
            continue
        points.append({"at_ms": ts, "src": "manual",
                       "left_xyz": l_xyz, "right_xyz": r_xyz,
                       "left_pose": _pose7(left.get("end_pose")),
                       "right_pose": _pose7(right.get("end_pose"))})
    points.sort(key=lambda point: point["at_ms"])
    return points


def build_motion_series(command_rows, takeover_rows, cap=_MOTION_POINT_CAP,
                        measured_rows=None):
    """运动波形轨（F7）：全量点列超 cap 均匀抽样降密（首尾必保），total 记
    全量数。两源皆无（老包/纯观测 run）→ None，前端按「无波形」一等退路。
    """
    points = _collect_motion_points(command_rows, takeover_rows, measured_rows)
    if not points:
        return None
    total = len(points)
    if total > cap:
        stride = max(1, -(-total // max(1, cap)))  # ceil
        picked = points[::stride]
        if picked[-1] is not points[-1]:
            # 末点必在（run/会话收尾位姿）——与 attach_takeover_samples 同款
            # 补位规则，严守 ≤cap。
            if len(picked) >= max(1, cap):
                picked = picked[:-1]
            picked.append(points[-1])
        points = picked
    return {"points": points, "total": total}


# 空闲区间（无动作段）判定阈值：相邻两个全量运动点的墙钟间隔 ≥ 150ms 即视为
# 无动作空闲（模型推理延迟、弹窗/语音输入等待、步间判定空档、含块间百毫秒级
# 微停顿——实测真机块内指令节拍 <50ms、块间停顿 195+ms，两档界限干净）。阈值
# 下限依据：人工段 state_sample 是 10Hz（100ms 节拍），动作期点距恒 < 阈值。
# （用户定调：连贯动作模式零微停顿，≥150ms 一律硬切跳过。）
_MOTION_IDLE_GAP_MS = 150


def motion_idle_ranges(command_rows, takeover_rows, start_ms=None, end_ms=None):
    """全量运动点列 → 时间轴上的无动作空闲区间（绝对墙钟毫秒，排序不重叠）。

    推导规则：
    - 只认非 branch 点（branch = 已回退作废的侧枝指令，其时段前端本就按
      「已否定」隐藏，不参与空闲判定，宁缺勿假）；
    - 相邻点距 ≥ _MOTION_IDLE_GAP_MS → 两点之间为空闲开区间；
    - 首点前（start_ms→首点）与末点后（末点→end_ms）的段同理判定
      （任务开头的模型思考/弹窗等待、收尾判定空档都是无动作段）；
    - 区间裁剪进 [start_ms, end_ms] 呈现边界。
    两源皆无 → 空列表（一等退路）。必须在**全量**点列上推导——抽样降密后
    的点距会被放大，直接把抽稀误判成空闲。
    （注：人工保持/判定弹窗等「模型停摆」的等待期，机械臂伺服锁位、画面
    静止——run-6afee5c1a4bf 帧差审计逐帧零位移——本就该作为空闲切掉，
    不存在「手臂在动但无打点」的形态：松手掰臂只发生在正式接管/回放
    段，而那两段有打点或本就隐藏。）"""

    points = [p["at_ms"] for p in
              _collect_motion_points(command_rows, takeover_rows)
              if p["src"] != "branch"]
    if not points:
        return []
    lo = start_ms if isinstance(start_ms, int) else None
    hi = end_ms if isinstance(end_ms, int) else None
    spans = []
    # 首点前的起步空闲（任务开始 → 第一段动作：模型首推理/输入等待）。
    if lo is not None and points[0] - lo >= _MOTION_IDLE_GAP_MS:
        spans.append((lo, points[0]))
    for prev, nxt in zip(points, points[1:]):
        if nxt - prev >= _MOTION_IDLE_GAP_MS:
            spans.append((prev, nxt))
    # 末点后的收尾空闲（最后动作 → 呈现终点：终局判定/等待）。
    if hi is not None and hi - points[-1] >= _MOTION_IDLE_GAP_MS:
        spans.append((points[-1], hi))
    return [{"start_ms": max(lo, s) if lo is not None else s,
             "end_ms": min(hi, e) if hi is not None else e}
            for s, e in spans if e - s >= _MOTION_IDLE_GAP_MS]

# ---------------------------------------------------------------------------
# 录制空窗口（record_skip_*）：「录制视频时跳过」四类不死内容的窗口推导。
#
# 四类（各自独立开关；全部默认关 = 旧行为全录）：
# - replay_adjust 回放调整：接管回放的 scrub/交接悬停段（动作轨 scheme=
#   "replay" 段——与回放页同一份 build_action_track 规则，防两套定义漂移）；
# - reason_input 理由输入：modal 等接管理由段（handoff_kind="reason"）∪
#   判定确认/理由弹窗的挂起窗口（watcher 行 confirmed/cancelled 墙钟）；
# - pause 任务暂停：操作员 /pause→/resume（events.jsonl 的 run.pause/
#   run.resume 系统事件对；暂停中按下接管以接管受理时刻收边——交权链接管
#   暂停哨兵，之后归接管各段，不再算「任务暂停」）。「暂停时录制时间也
#   停」（用户定调）：暂停窗里的样本不进视频，视频时长自然不含暂停段；
# - vla_wait VLA 传输/推理等待：全量「无动作空闲」（motion_idle_ranges
#   同一阈值）− 以上三类窗口——与三类的开关状态无关地先剔除，否则只开
#   vla_wait 会把暂停/理由/回放调整段也当「模型等待」剪掉，独立开关形同
#   虚设。
#
# 明确不算空窗口：已执行·已否定（rolled_back）——机械臂物理走过的主线
# 内容，哪怕后来被接管回放决策作废，也照常录制（用户定调）。
#
# windows = 分类台账（审计/呈现用，与开关无关恒全量推导）；ranges = 只按
# 启用类合并后的实际剪集——编码过滤与时间线压缩两端共用的唯一真值：样本
# 头戳 ts ∈ [start_ms, end_ms) 即被剪（编码丢帧），剪集的墙钟跨度在视频
# 里零宽（绑帧/seek 压缩映射），两端规则同一份。
RECORD_SKIP_KINDS = ("replay_adjust", "reason_input", "pause", "vla_wait")

RECORD_SKIP_KIND_LABELS = {
    "replay_adjust": "回放调整",
    "reason_input": "理由输入",
    "pause": "任务暂停",
    "vla_wait": "VLA 传输/推理等待",
}


def normalize_record_skip_flags(flags):
    """record_skip 配置 → 四键布尔字典（缺省恒 False = 不跳过，旧行为）。"""
    flags = flags if isinstance(flags, dict) else {}
    return {kind: bool(flags.get(kind)) for kind in RECORD_SKIP_KINDS}


def _merge_windows(windows):
    """[(start, end)] → 升序合并（重叠/相接并段）的 [{start_ms, end_ms}]。"""
    spans = sorted(
        (int(s), int(e)) for s, e in (windows or [])
        if isinstance(s, int) and isinstance(e, int) and e > s)
    merged = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return [{"start_ms": start, "end_ms": end} for start, end in merged]


def _subtract_windows(base, cuts):
    """[(s,e)] 基集 − [(s,e)] 剪集 → 残余 [{start_ms,end_ms}]（区间差）。"""
    pieces = [(int(s), int(e)) for s, e in (base or [])
              if isinstance(s, int) and isinstance(e, int) and e > s]
    for cut_s, cut_e in sorted(
            (int(s), int(e)) for s, e in (cuts or [])
            if isinstance(s, int) and isinstance(e, int) and e > s):
        remain = []
        for start, end in pieces:
            if cut_e <= start or cut_s >= end:
                remain.append((start, end))
                continue
            if start < cut_s:
                remain.append((start, cut_s))
            if cut_e < end:
                remain.append((cut_e, end))
        pieces = remain
        if not pieces:
            break
    return _merge_windows(pieces)


def _clamp_windows(windows, lo, hi):
    """[(s,e)] 钳进 [lo, hi]（传 None 的一侧不钳），再合并。"""
    clipped = []
    for s, e in windows or []:
        s2 = max(s, lo) if isinstance(lo, int) else s
        e2 = min(e, hi) if isinstance(hi, int) else e
        if e2 > s2:
            clipped.append((s2, e2))
    return _merge_windows(clipped)


def _pause_windows(input_events, takeover_events, started_ms, ended_ms):
    """run.pause / run.resume 系统事件（events.jsonl）→ 任务暂停 [(s,e)]。

    开窗 = run.pause（操作员 /pause，源头唯一——弹窗/接管交接的 pause 哨兵
    各有自己的 owner，不发这个事件）；关窗 = run.resume。未关窗的收边次序：
    首个接管起点（暂停中按下接管：哨兵所有权转移给交权链，恢复不再发
    run.resume——之后的内容归接管各段）→ ended_ms。起点未知的行跳过。"""
    windows = []
    open_start = None
    for ev in input_events or []:
        kind = ev.get("kind")
        ts = _float_or_none(ev.get("at"))
        ts_ms = int(round(ts * 1000.0)) if ts else None
        if ts_ms is None:
            continue
        if kind == "run.pause":
            if open_start is None:
                open_start = ts_ms
        elif kind == "run.resume":
            if open_start is not None and ts_ms > open_start:
                windows.append((open_start, ts_ms))
            open_start = None
    if open_start is not None:
        close = None
        for ev in takeover_events or []:
            if ev.get("event") not in TAKEOVER_START_EVENTS:
                continue
            t = (_int_or_none(ev.get("requested_at_unix_ms"))
                 or _int_or_none(ev.get("timestamp_unix_ms")))
            if t is not None and t > open_start:
                close = t if close is None else min(close, t)
        if close is None:
            close = ended_ms
        if isinstance(close, int) and close > open_start:
            windows.append((open_start, close))
    return windows


def _judge_dialog_windows(events):
    """判定确认/理由弹窗的挂起窗 → [(s, e)]：watcher 行的触发墙钟到确认/
    取消墙钟（此期间运动环被相位门挂起，操作员在弹窗里读题/输理由）。
    起 = triggered_ts_unix_ms（kimi 头）→ ts_unix_ms（假名）→ ts（秒）；
    终 = confirmed_at_unix_ms ?? cancelled_at_unix_ms。终 ≤ 起（秒级防抖
    连击/无时钟旧行）零宽滤掉。"""
    windows = []
    for ev in events or []:
        end = (_int_or_none(ev.get("confirmed_at_unix_ms"))
               or _int_or_none(ev.get("cancelled_at_unix_ms")))
        if end is None:
            continue
        start = (_int_or_none(ev.get("triggered_ts_unix_ms"))
                 or _int_or_none(ev.get("ts_unix_ms")))
        if start is None:
            ts = _float_or_none(ev.get("ts"))
            start = int(round(ts * 1000.0)) if ts else None
        if start is None or end <= start:
            continue
        windows.append((start, end))
    return windows


def _merge_windows_with_kinds(kinded):
    """[(kind, s, e)] → 跨类合并的 [{start_ms, end_ms, kinds:[...]}]。"""
    windows = _merge_windows([(s, e) for _kind, s, e in kinded])
    out = []
    for window in windows:
        kinds = [kind for kind in RECORD_SKIP_KINDS
                 if any(s < window["end_ms"] and e > window["start_ms"]
                        for k, s, e in kinded if k == kind)]
        out.append({"start_ms": window["start_ms"], "end_ms": window["end_ms"],
                    "kinds": kinds})
    return out


def build_record_skip_windows(flags, *, run_meta, started_ms, ended_ms,
                              takeover_events, watcher_events, vla_events,
                              input_events, command_trajectory,
                              takeover_trajectory):
    """四类空窗口一次性推导（收割期唯一计算点；录制前后端共享本规则）。

    返回 {"flags": 四键布尔, "windows": {kind: [{start_ms,end_ms}]},
    "ranges": 启用类合并剪集 [{start_ms,end_ms,kinds}]}。边界数据缺失
    （无起/终点）→ 全空（一等退路：不剪）。"""
    flags = normalize_record_skip_flags(flags)
    windows = {kind: [] for kind in RECORD_SKIP_KINDS}
    result = {"flags": flags, "windows": windows, "ranges": []}
    lo = started_ms if isinstance(started_ms, int) else None
    hi = ended_ms if isinstance(ended_ms, int) else None
    if lo is None or hi is None or hi <= lo:
        return result
    # 接管两大类：与回放页同一份动作轨规则（build_action_track），回放调整
    # /等接管理由的判定细节（modal 拆分、直接接管不算）只维护这一处。
    cycles_total, final_cycles = vla_cycle_stats(vla_events)
    actions = build_action_track(
        run_meta or {}, lo, hi, takeover_events, cycles_total, final_cycles,
        vla_events, takeover_trajectory=takeover_trajectory,
        command_trajectory=command_trajectory)
    replay_windows = [(a["start_ms"], a["end_ms"]) for a in actions
                      if a["scheme"] == "replay"]
    reason_windows = [(a["start_ms"], a["end_ms"]) for a in actions
                      if a["scheme"] == "handoff"
                      and a["handoff_kind"] == "reason"]
    reason_windows += _judge_dialog_windows(watcher_events)
    pause = _pause_windows(input_events, takeover_events, lo, hi)
    # rolled_back = 物理上已经执行、后来被回放分叉否定的区间。它不属于
    # 空窗口；尤其 branch_point 会从 idle 点列中剔除，若不把动作区间加入
    # 扣除集，vla_wait 会把这段墙钟误判成等待并剪掉视频。
    rolled_back_windows = [(a["start_ms"], a["end_ms"]) for a in actions
                           if a.get("rolled_back")]
    # branch_point 是被否定侧枝真实发出的指令点；相邻侧枝点之间即使没有
    # cycle 行，也不能让 vla_wait 把这段物理执行画面剪掉。
    branch_times = sorted(
        int(row.get("timestamp_unix_ms"))
        for row in command_trajectory or []
        if row.get("event") == "branch_point"
        and isinstance(row.get("timestamp_unix_ms"), int))
    branch_windows = ([(branch_times[0], branch_times[-1])]
                      if len(branch_times) >= 2
                      and branch_times[-1] > branch_times[0] else [])
    idle = [(item["start_ms"], item["end_ms"]) for item in motion_idle_ranges(
        command_trajectory, takeover_trajectory, lo, hi)]
    others = _merge_windows(replay_windows + reason_windows + pause
                            + rolled_back_windows + branch_windows)
    # _clamp_windows 返回 wire 字典；区间差函数使用 (start, end) 元组。
    # 先统一回元组再做扣除，否则 vla_wait 会被静默算成空集，导致该开关
    # 永远无法从视频中剪掉 VLA 传输/推理等待段。
    idle_clamped = _clamp_windows(idle, lo, hi)
    windows.update({
        "replay_adjust": _clamp_windows(replay_windows, lo, hi),
        "reason_input": _clamp_windows(reason_windows, lo, hi),
        "pause": _clamp_windows(pause, lo, hi),
        "vla_wait": _subtract_windows(
            [(w["start_ms"], w["end_ms"]) for w in idle_clamped],
            [(w["start_ms"], w["end_ms"]) for w in others]),
    })
    kinded = [(kind, w["start_ms"], w["end_ms"])
              for kind in RECORD_SKIP_KINDS if flags[kind]
              for w in windows[kind]]
    result["ranges"] = _merge_windows_with_kinds(kinded)
    return result


def _sample_skip_frames(samples, ranges):
    """samples × 剪集 → 每样本的视频帧号列表（被剪 = None）。

    序号摆位契约的剪集版：帧号 = 序号 − 它之前被剪的样本数（编码丢帧按
    同一份 ts ∈ 剪集 规则执行，两端自洽）。无剪集/无样本 → None（零成本
    路径，绑帧回落旧公式）。"""
    if not ranges or not samples:
        return None
    ends = [r["end_ms"] for r in ranges]
    frame_of = []
    dropped = 0
    for index, sample in enumerate(samples):
        ts = _int_or_none(sample.get("timestamp_unix_ms"))
        in_drop = False
        if ts is not None:
            i = bisect.bisect_right(ends, ts)
            if i < len(ranges) and ranges[i]["start_ms"] <= ts:
                in_drop = True
        if in_drop:
            dropped += 1
            frame_of.append(None)
        else:
            frame_of.append(index - dropped)
    return frame_of


def _compress_video_ms(ts_ms, t0_ms, ranges):
    """剪集包：墙钟 → 视频呈现毫秒（锚 = t0）；落在剪集内 → 该段左缘压缩位
    （与前端 buildVideoSkipAnchor.compressMs 同一公式，两端必须同步演进）。"""
    removed = 0
    for r in ranges or []:
        s, e = max(t0_ms, r["start_ms"]), r["end_ms"]
        if e <= s:
            continue
        if ts_ms < s:
            break
        if ts_ms < e:
            return max(0, (s - t0_ms) - removed)
        removed += e - s
    return max(0, (ts_ms - t0_ms) - removed)


def _expand_video_ms(video_ms, t0_ms, ranges):
    """剪集包：视频呈现毫秒 → 墙钟（压缩位落在剪集右缘 → 切点之后）。"""
    removed = 0
    for r in ranges or []:
        s, e = max(t0_ms, r["start_ms"]), r["end_ms"]
        if e <= s:
            continue
        if video_ms < (s - t0_ms) - removed:
            break
        removed += e - s
    return t0_ms + video_ms + removed


def _trajectory_point_times(command_rows):
    """trajectory.jsonl → (主线 index→墙钟 dict, 侧枝点最小墙钟)。

    fork_at 只重编号新主线、侧枝点保原全局 index 与原墙钟（motion
    replay.dump_jsonl）——两者都是「这条指令真的发出去的墙钟」。"""
    active = {}
    branch_min = None
    for row in command_rows or []:
        event = row.get("event")
        if event not in ("point", "branch_point"):
            continue
        ts = _int_or_none(row.get("timestamp_unix_ms"))
        if ts is None:
            continue
        if event == "branch_point":
            branch_min = ts if branch_min is None else min(branch_min, ts)
            continue
        index = _int_or_none(row.get("index"))
        if index is not None:
            active[index] = ts
    return active, branch_min


def rollback_anchor_ms(session, command_rows):
    """回退点墙钟 = fork cursor 指向的轨迹点发出时刻——「已执行·被否定」
    墙的左缘。cursor 所指点保留在新主线（fork prefix）；取不到（插值锚点
    重编号/索引漂移）退归枝首个点的时刻；轨迹档缺失 → None（调用方退回
    会话起点，效果 = 不再单独标定被否定区，退化回旧的整段回放调整）。"""
    cursor = _float_or_none(session.get("cursor_index"))
    if cursor is None:
        return None
    active, branch_min = _trajectory_point_times(command_rows)
    if not active and branch_min is None:
        return None
    base = max(0, int(cursor))
    if base in active:
        return active[base]
    for delta in range(1, 4):
        for candidate in (base + delta, base - delta):
            if candidate in active:
                return active[candidate]
    return branch_min


def _split_rolled_back(windows, regions):
    """窗口残片按「被否定区」([回退点墙钟, 接管受理]) 切开打 rolled_back 标。

    windows: [(start, end, cycle, timing)] → [(start, end, cycle, timing,
    rolled)]。regions 互不重叠（每会话至多一条，会话按 start 排序）；region
    内重叠部分整片置 True，边界处先切开保证残片各归各。"""
    out = []
    for start, end, cycle, timing in windows:
        pieces = [(start, end, False)]
        for lo, hi in regions:
            nxt = []
            for piece_start, piece_end, flag in pieces:
                if hi <= piece_start or lo >= piece_end:
                    nxt.append((piece_start, piece_end, flag))
                    continue
                if piece_start < lo:
                    nxt.append((piece_start, lo, flag))
                if max(piece_start, lo) < min(piece_end, hi):
                    nxt.append((max(piece_start, lo), min(piece_end, hi), True))
                if piece_end > hi:
                    nxt.append((hi, piece_end, flag))
            pieces = [(a, b, f) for a, b, f in nxt if a < b]
        out.extend((a, b, cycle, timing, flag) for a, b, flag in pieces)
    return out


def _split_manual_rolled_back(actions, regions):
    """人工接管段按「被否定区」切开打 rolled_back 标（二次接管拨回进前一次
    接管的人工段时）。

    接管回放是全段可回的：遥操指令同样进 CommandTrajectory（teleop 与模型
    chunk 同一条轨迹），后一次接管的回放游标可以拨回进**前一次接管的人工
    操控段**——确认后 fork_at 把游标之后的指令（含那段人工遥操）整枝作废。
    此前被否定区只给模型段打标：人工段里已被删除的部分在回看里没有呈现，
    连贯动作也照旧把它计入。这里把罩住的人工段残片切开：rolled 残片打
    rolled_back（前端画虚线「已否定」块、连贯动作剪掉），幸存残片原样；
    会话级汇总字段（sample_total 全量计数、result 终局）只留末块——逐块
    重复会让前端误加（与模型段 cycles 只落首段同款纪律）。"""
    if not regions:
        return actions
    out = []
    for action in actions:
        if action.get("scheme") != "manual":
            out.append(action)
            continue
        spans = _split_rolled_back(
            [(action["start_ms"], action["end_ms"], None, None)], regions)
        pieces = [(piece_start, piece_end, rolled)
                  for piece_start, piece_end, _, _, rolled in spans]
        if len(pieces) == 1 and not pieces[0][2]:
            out.append(action)  # 未被否定区触碰——原样保留（同一引用）。
            continue
        samples = action.get("samples") or []
        last_index = len(pieces) - 1
        for index, (piece_start, piece_end, rolled) in enumerate(pieces):
            last = index == last_index
            piece_samples = [
                sample for sample in samples
                if piece_start <= sample.get("at_ms", -1) < piece_end
                or (last and sample.get("at_ms") == piece_end)]
            detail = action.get("detail") or ""
            if rolled:
                detail += ("；后被接管回放否定"
                           "（回滚分叉点之后，物理走过但已作废）")
            out.append({
                **action,
                "start_ms": piece_start, "end_ms": piece_end,
                "rolled_back": True if rolled else None,
                "samples": piece_samples or None,
                "sample_total": action.get("sample_total") if last else None,
                "result": action.get("result") if last else None,
                "detail": detail,
            })
    return out


def _fmt_cursor(value):
    """游标值紧凑格式化：整值去小数点（18.0 → 18），None 原样窄字。"""
    if value is None:
        return None
    return f"{int(value)}" if float(value).is_integer() else f"{value:g}"


def _replay_phase_detail(session, start_ms, end_ms, fork, include_result=False):
    """回放调整段悬停摘要（接管受理→遥操投入，机械臂沿已执行轨迹回放）。

    这段墙钟里没有「新产生的操作数据」：画面在录、命令在走，但统统是旧
    轨迹的搬运——与真实的人工遥操严格分家呈现。"""
    bits = ["回放调整（接管受理→遥操投入，机械臂沿模型已执行轨迹回放，非人工数据）"]
    source = session.get("source")
    if source:
        bits.append(f"来源 {source}")
    if start_ms is not None and end_ms is not None:
        bits.append(f"{round(max(0, end_ms - start_ms) / 1000.0, 1)}s")
    pressed = session.get("pressed_ms")
    requested = session.get("start_ms")
    if pressed is not None and requested is not None and pressed < requested:
        bits.append(f"按键→受理 {requested - pressed}ms")
    reason = session.get("reason")
    if reason:
        bits.append(f"理由「{reason}」")
    handoff = session.get("handoff_ms")
    if handoff is not None:
        bits.append(f"交权 {round(handoff / 1000.0, 1)}s")
    fork = fork or {}
    cursor_index = _fmt_cursor(fork.get("cursor_index"))
    cursor_total = _fmt_cursor(fork.get("cursor_total"))
    if cursor_index is not None:
        pct = (f"{round((fork.get('cursor_fraction') or 0.0) * 100)}%"
               if fork.get("cursor_fraction") is not None else "?")
        bits.append(f"游标拨回 {cursor_index}/{cursor_total}（{pct}）")
    scrub = fork.get("scrub_samples") if fork else None
    if scrub:
        bits.append(f"回放采样 {scrub} 步")
    directions = fork.get("directions") if fork else None
    if directions:
        bits.append(f"拨向 {' → '.join(directions)}")
    # 终局只在「回放调整段即会话末段」（确认后遥操未投入）时复述——正常
    # 会话的结局由人工段 detail 承载，两段复述同一件事是噪声。
    result = session.get("result") if include_result else None
    if result:
        label = _RESULT_LABELS.get(result, result)
        extra = session.get("stage") or session.get("error")
        bits.append(f"{label}（{extra}）" if extra else label)
    return "，".join(bits)


def _fork_of(session):
    """会话 → 契约 fork 子对象（无 takeover_replay_confirmed 则 None——没走回放
    调整的会话没有分叉点）。cursor_total 取**确认前**最后一条 axis 行（确认后
    操作员可能又推动了游标，那是新侧枝的探索，不属于本次分叉）。"""
    confirmed = session.get("confirmed_ms")
    if confirmed is None:
        return None
    cursor_index = _float_or_none(session.get("cursor_index"))
    cursor_total = None
    directions = []
    scrub_samples = 0
    for ts, ev in session.get("axis") or []:
        scrub_samples += 1
        direction = ev.get("direction")
        # 去重相邻重复：~100ms/条的高频行压缩成方向变化序列。
        if direction and (not directions or directions[-1] != direction):
            directions.append(str(direction))
        if ts <= confirmed and ev.get("cursor_total") is not None:
            cursor_total = _int_or_none(ev.get("cursor_total"))
    fraction = None
    if cursor_total and cursor_index is not None:
        fraction = round(cursor_index / cursor_total, 4)
    return {
        "at_ms": confirmed,
        "cursor_index": cursor_index,
        "cursor_total": cursor_total,
        "cursor_fraction": fraction,
        "scrub_samples": scrub_samples,
        "directions": directions,
    }


def _awaited_reason(session):
    """本会话是否**真的**等过接管理由（= [受理, 交权] 是不是「人工处理」阶段）。

    唯一真值 = 接管受理事件自报的 awaiting_reason（takeover_required 且非发车
    即接管；直接接管恒 false）。事件没带这个键（2026-09 之前的旧档）才退回
    「有理由提交记录」——提交过理由就说明扣过门。两者皆无 = 直接接管：受理→
    交权只是运动环收手 + 厂商遥操拉起的机械空档，**不构成阶段**（现场指正：
    此前每个直接接管的人工段前都凭空多出一小段「人工处理」，连贯动作还把它
    当非人工数据剪掉，段头真实遥操被吃掉）。"""
    awaiting = session.get("awaiting_reason")
    if awaiting is not None:
        return bool(awaiting)
    return session.get("reason_ms") is not None


def _handoff_detail(session, start_ms, end_ms, awaited_reason):
    """人工处理（交接悬停）段的悬停摘要（F14）：这段时间机械臂**未被人操控**，
    不属于人工操控数据——modal（理由必填+非并行）下 [受理, 理由提交] 是操作员
    在弹窗里想/说/写理由；其后的 […, 交权] 是哨兵落下后等厂商遥操拉起的交接
    空档（无 fork 且等过理由时两截连成本段一整段）。直接接管不会走到这里：
    那种会话整段按一次人工接管呈现，不存在人工处理阶段（见 _awaited_reason）。"""

    bits = []
    if awaited_reason:
        bits.append("等接管理由（弹窗/语音/文字输入）")
    else:
        bits.append("交接悬停（哨兵已落，等厂商遥操拉起）")
    if session.get("reason"):
        bits.append(f"理由「{session['reason']}」")
    source = session.get("source")
    if source:
        bits.append(f"来源 {source}")
    bits.append(f"悬停 {round(max(0, end_ms - start_ms) / 1000.0, 1)}s")
    return "，".join(bits)


def _manual_detail(members, span_start=None, span_end=None):
    """人工段悬停摘要（契约 detail 文本）：会话逐个列出来源/时长/交权耗时/接管
    理由/轨迹统计/结局。会话重叠合并的段用「；」串接，单会话即一条可读句。
    span_start/end = 单会话被三分段裁剪后的真实段区间（F8：黄段从遥操投入
    起，会话起点在回放调整段那边）——给了就按段区间算时长，不给按会话。"""
    parts = []
    for index, session in enumerate(members):
        bits = ["人工接管"]
        if session.get("source"):
            bits.append(f"来源 {session['source']}")
        start, end = session.get("start_ms"), session.get("end_ms")
        if index == 0 and span_start is not None:
            start = span_start
        if index == len(members) - 1 and span_end is not None:
            end = span_end
        if start is not None and end is not None:
            bits.append(f"{round(max(0, end - start) / 1000.0, 1)}s")
        if session.get("handoff_ms") is not None:
            bits.append(f"交权 {round(session['handoff_ms'] / 1000.0, 1)}s")
        pressed = session.get("pressed_ms")
        # 实体键按下→server 受理的入栈滞后（只在两钟都在且差为正时展示，
        # 负值=时钟毛刺不出）。span_start 改写段起点（三分段/无 fork 拆分）
        # 时按下挂在更前的受理侧段（受理时刻在那边）——拿遥操投入钟当起点
        # 会把「按键→交权」全程错标成入栈滞后，这行不在这里出。
        if (pressed is not None and start is not None and pressed < start
                and span_start is None):
            bits.append(f"按键→受理 {start - pressed}ms")
        if session.get("reason"):
            bits.append(f"理由「{session['reason']}」")
        trajectory = session.get("trajectory")
        if isinstance(trajectory, dict) and trajectory.get("sample_count") is not None:
            left = trajectory.get("left_path_m")
            right = trajectory.get("right_path_m")
            sample_total = session.get("sample_total") or 0
            # F5.1: 点级轨迹已随 action 带 samples（抽样），detail 里点明
            # 全量/抽样数——路径统计是会话汇总，点级才是逐帧可对齐的轨迹。
            detail_suffix = (f"（点级 {sample_total} 帧）" if sample_total
                             else "")
            if left is not None and right is not None:
                bits.append(
                    f"轨迹 左/右臂 {left}m/{right}m、采样 "
                    f"{trajectory['sample_count']} 帧{detail_suffix}")
            else:
                bits.append(
                    f"轨迹采样 {trajectory['sample_count']} 帧{detail_suffix}")
        result = session.get("result")
        if result:
            label = _RESULT_LABELS.get(result, result)
            extra = session.get("stage") or session.get("error")
            bits.append(f"{label}（{extra}）" if extra else label)
        else:
            bits.append("未收口（无终局事件，按 run 结束截断）")
        parts.append("，".join(bits))
    return "；".join(parts)


def _action_shape(start_ms, end_ms, scheme, label, detail, **extra):
    """契约 action 骨架：显式补齐全部键（含默认 null），前端不必做存在性分叉。"""
    return {
        "start_ms": start_ms, "end_ms": end_ms, "scheme": scheme, "label": label,
        "detail": detail, "session_id": None, "source": None, "result": None,
        "handoff_ms": None, "active_at_ms": None, "cycles": None, "fork": None,
        # F5.2: 接管实体键按下墙钟（header.stamp 真值）——与 requested_ms
        # （server 受理时刻）之差即「按键→受理」的入栈滞后；模型段恒 null。
        "pressed_ms": None,
        # F3.8: 模型 cycle 段的窗口来源（"measured"|"estimated"）；RTC 连续带
        # 合并多拍时若实测/推算混合则为 "mixed"；人工段等其余 action 恒 null。
        "timing": None,
        # RTC 连续带的逐拍来源与计数（加性 wire，2026-11）：合并后单块不能再
        # 用一拍的时间成色代表整段——timing_counts 给出实测/推算拍数，
        # rtc_chunks 按拍列出 cycle/来源/session_id。非 RTC 段恒 null。
        "timing_counts": None,
        "rtc_chunks": None,
        # 该拍/该带所属的物理 RTC stream session（stop→restart 会换新 id）；
        # 只有 RTC cycle 段非 null，人工段/旧档恒 null。
        "rtc_session_id": None,
        "rtc_cycle": None,
        "vla_uri": None,
        # 帧身份（加性 wire 键，2026-09）：模型 cycle 段 = 本拍 VLA 推理所用
        # 观测的 **front 相机头戳**（vla.log 的 obs_front_ts_unix_ms）。录制样本
        # 的枢轴就是 front 头戳，拿它去 state.json.samples[] 里找即得录制帧号
        # ——「模型执行的运动帧 ↔ 录制帧」在底层对齐（与 watcher 判定帧的
        # snap_ts 同口径）。人工段/无观测身份恒 null。
        "obs_frame_ms": None,
        # 已执行·已否定（F8）：段在回滚分叉点之后的部分——物理上走过，但
        # 被接管回放决策作废（模型段；人工段在二次接管把游标拨回进前一次接
        # 管时同样会被切开打标）；前端画成回退虚线块，与正常段区分。
        "rolled_back": None,
        # 失败/中止的模型执行尝试（2026-10 加性键）：这一拍真的跑了（波形/
        # 画面里看得见运动），但以错误收尾（joint velocity guard 等），没有
        # cycle_complete。error 是底层错误原文；正常段/人工段恒 null。
        "failed": None, "error": None,
        # F5.1: 人工接管段的点级轨迹（takeover_trajectory state_sample 抽样；
        # 模型段/无数据段恒 null——模型段的底层真值在包内 trajectory.jsonl）。
        "samples": None, "sample_total": None,
        # 交接段性质（加性 wire 键，2026-09 现场指正）："reason" = 这一段是
        # 「等接管理由」——理由必填扣门中的人工处理阶段，机械臂未被人操控，
        # 连贯动作可以剪；其余段恒 null。**直接接管的受理→交权机械空档不再
        # 出段**：它整段并入人工接管，前端不许再凭 handoff_ms 猜出一个阶段。
        "handoff_kind": None,
        **extra,
    }


# RTC continuous：vla.log 的 cycle 窗口是「旧 chunk 播完前后」的估算窗口，
# 而实际上下一个 chunk 在旧 chunk 播放期间已经装载；逐拍画块会把重叠执行
# 切成带 ~200ms 空档的块（run-4f2cdab67191 现场反馈）。只要 echo 的 RTC
# 事件存在，就把相邻估算窗口合并为一条连续带，handoff 只作为带内刻度保留。
_RTC_CONTINUOUS_MERGE_GAP_MS = 800


def _rtc_continuous_handoff_count(vla_events) -> int:
    return sum(1 for ev in vla_events or []
               if ev.get("phase") == "rtc_stream_handoff")


def _rtc_cycle_sessions(vla_events):
    """RTC cycle → 该拍所属的物理 stream session_id（vla.log 追加顺序即时间序）。

    measured 的 rtc_chunk_window 行自带 session_id；被抢占的 cycle_preempted/
    cycle_complete 估算行通常不带，按日志顺序继承最近一次观测到的 RTC 会话。
    真实的 stop→新会话会分配新 session_id，因此这张表就是合并边界：连续带
    不得跨不同 session 拼接（同一次 stop 的末尾中断拍仍归属旧会话，留在带内）。
    全程没有 session_id 的旧档两两为 None，仍按原有时间间隔规则合并。
    """
    sessions = {}
    current = None
    current_cycle = -1
    for ev in vla_events or []:
        if not isinstance(ev, dict):
            continue
        phase = ev.get("phase")
        sid = str(ev.get("session_id") or "") or None
        cycle = _int_or_none(ev.get("cycle"))
        if phase in ("rtc_stream_handoff", "rtc_chunk_window",
                     "rtc_prefix_budget", "rtc_request",
                     "rtc_stream_stopped") and sid:
            # A late physical window is authoritative for its own cycle, but
            # cannot rewind the session inherited by subsequent estimated rows.
            if current is None or (cycle is not None and cycle >= current_cycle):
                current = sid
                if cycle is not None:
                    current_cycle = cycle
        if cycle is None:
            continue
        if phase == "rtc_chunk_window" and sid:
            # 窗口自己的会话是物理事实，优先于顺序继承。
            sessions[cycle] = sid
        elif phase in ("rtc_chunk_window", "cycle_complete",
                       "cycle_preempted", "cycle_failed"):
            # 旧 emitter 的 rtc_chunk_window 可能没带 session_id；估算/被抢占
            # 行本来就不带。都按同一日志顺序继承当前物理会话，避免把同一会话
            # 的中间拍误判成「未知会话」而切断连续带。
            sessions.setdefault(cycle, current)
    return sessions


def _rtc_chunk_provenance(action):
    """单个 RTC cycle 的逐拍来源（cycle/窗口来源/物理会话）。"""
    return {
        "cycle": action.get("rtc_cycle"),
        "timing": action.get("timing"),
        "session_id": action.get("rtc_session_id"),
        "vla_uri": action.get("vla_uri"),
    }


def _rtc_timing_counts(chunks):
    measured = sum(1 for chunk in chunks or []
                   if chunk.get("timing") == "measured")
    estimated = sum(1 for chunk in chunks or []
                    if chunk.get("timing") == "estimated")
    return measured, estimated


def _merge_rtc_continuous_actions(actions, vla_events):
    """RTC continuous 的逐拍窗口 → 连续动作带 + handoff 刻度。

    仅合并同一物理 RTC 会话内相邻、未被回滚/失败标记的 model 动作；人工接管、
    回放调整等非 model 段仍保持独立，不跨越它们合并。窗口间隔仍设上限
    （800ms），避免把真正的停机也画成连续。不同 rtc_session_id 永不合并：
    stop→重启会分配新会话，间隔再小也是两条带（run-8771b9b4a6c5 真实重启）。

    合并带保留逐拍来源（rtc_chunks + timing_counts）。旧实现只要末拍是推算
    就把整条带标成 estimated，抹掉了前面所有实测拍；现在带级 timing 为
    measured/estimated/mixed 三值之一，mixed 明确表示「部分实测、部分推算」。
    返回原 actions（非 RTC run 完全不变）。
    """
    events = list(vla_events or [])
    if not any(ev.get("phase") == "rtc_continuous_enabled" for ev in events):
        return actions
    handoff_events = _rtc_continuous_handoff_count(events)
    merged = []
    for action in actions:
        if (action.get("scheme") != "model" or action.get("rolled_back")
                or action.get("failed")):
            merged.append(action)
            continue
        previous = merged[-1] if merged else None
        if (previous is not None
                and previous.get("scheme") == "model"
                and not previous.get("rolled_back")
                and not previous.get("failed")
                and previous.get("rtc_session_id") == action.get("rtc_session_id")
                and action["start_ms"] >= previous["end_ms"]
                and action["start_ms"] - previous["end_ms"] <= _RTC_CONTINUOUS_MERGE_GAP_MS):
            previous["end_ms"] = max(previous["end_ms"], action["end_ms"])
            previous["cycles"] = (previous.get("cycles") or 0) + (action.get("cycles") or 0)
            chunks = previous.get("rtc_chunks")
            if not isinstance(chunks, list):
                chunks = [_rtc_chunk_provenance(previous)]
            chunks = chunks + [_rtc_chunk_provenance(action)]
            previous["rtc_chunks"] = chunks
            previous["vla_uri"] = None
            measured, estimated = _rtc_timing_counts(chunks)
            previous["timing_counts"] = {
                "measured": measured, "estimated": estimated,
            }
            previous["timing"] = (
                "mixed" if measured and estimated
                else "measured" if measured
                else "estimated" if estimated
                else previous.get("timing"))
            previous.setdefault("handoffs_ms", []).append(action["start_ms"])
            previous["rtc_continuous"] = True
            # 合并段跨多帧，单帧身份不再成立，避免前端误指认某一帧。
            previous["obs_frame_ms"] = None
        else:
            merged.append(action)
    for action in merged:
        if (action.get("scheme") != "model" or action.get("rolled_back")
                or action.get("failed") or not action.get("rtc_continuous")):
            continue
        handoffs = action.get("handoffs_ms") or []
        cycles = int(action.get("cycles") or 0)
        action["rtc_handoffs"] = len(handoffs)
        action["label"] = f"RTC · {cycles} 拍"
        detail = f"RTC 连续执行：{cycles} 拍；{len(handoffs)} 次交接"
        if handoff_events:
            detail += f"（vla.log 记录 {handoff_events} 次 handoff）"
        counts = action.get("timing_counts") or {}
        measured = int(counts.get("measured") or 0)
        estimated = int(counts.get("estimated") or 0)
        if measured and estimated:
            detail += (f"；窗口来源 {measured} 拍实测命令墙钟 + "
                       f"{estimated} 拍推算（不是实测）")
        elif measured:
            detail += f"；窗口来源 {measured} 拍均为实测命令墙钟"
        elif action.get("timing") == "estimated":
            detail += "；窗口按 vla.log 推算，实际命令交接更短"
        action["detail"] = detail
    return merged


def _align_rtc_bands_to_motion(actions, motion_points, ended_ms):
    """RTC 连续带尾端按实测运动收边，别停在估算 cycle 窗口末尾。

    vla.log 的 cycle 窗口在最后一拍只覆盖到「本拍 motion_ms」；RTC 队列在
    最后一拍之后仍可能继续消费未来 tick，波形会持续到停止哨兵。把每个 RTC
    带尾端延伸到该带边界内最后一个实测运动点。保留原始命令窗口起点：
    TCP 位移阈值不能裁掉已下发的夹爪动作、微小位移或缓起步。非 RTC run 不改。
    """
    moving = _motion_moving_times(motion_points or [], end_ms=ended_ms)
    if not moving or not any(action.get("rtc_continuous") for action in actions):
        return actions
    for index, action in enumerate(actions):
        if not action.get("rtc_continuous") or action.get("rolled_back"):
            continue
        boundary = (actions[index + 1]["start_ms"]
                    if index + 1 < len(actions) else ended_ms)
        candidates = [stamp for stamp in moving
                      if action["start_ms"] < stamp <= boundary]
        if not candidates:
            continue
        last_motion = max(candidates)
        changed = False
        if last_motion > action["end_ms"]:
            action["end_ms"] = last_motion
            changed = True
        if changed:
            detail = action.get("detail") or ""
            note = "尾端按实测运动延伸（保留命令窗口起点）"
            if note not in detail:
                action["detail"] = detail + "；" + note
    return actions


def build_action_track(run_meta, started_ms, ended_ms, takeover_events,
                       cycles_total, final_cycles, vla_events=None,
                       takeover_trajectory=None, command_trajectory=None,
                       robot_rpc_events=None, motion_points=None):
    """actions 轨道组装（规则见模块头「2.」）。run_mode=='watcher' 且为缺省
    model 方案（纯观测 run，无运动）→ 空；execution_scheme=='manual'（人工
    遥操发射、模型从未驱动）→ 整段单人工段。"""
    if started_ms is None:
        return []
    hi = ended_ms if ended_ms is not None else started_ms
    # manual 分支必须先于 watcher 早退判定：/run 校验强制 manual 恒搭配
    # run_mode=watcher，放在后面就是死代码——真实的人工遥操 run 全部走成
    # 「无运动」空轨道（事故 brain-4131659c：回看里运动数据整条消失）。
    if run_meta.get("execution_scheme") == "manual":
        # takeover 审计只记「模型 run 的接管切换」，manual 方案发射的 run 没有
        # takeover.jsonl——按发射方案诚实标注整段人工（区别于中途的人工接管）。
        return [_action_shape(
            started_ms, hi, "manual", "人工执行",
            "人工遥操执行（run 以 manual 方案发射，全程无模型驱动段）")]
    if run_meta.get("run_mode") == "watcher":
        # 缺省 model 方案的 watcher-only run = 纯观测（平台不驱动机械臂）→
        # 运动轨道诚实留空。
        return []

    sessions = aggregate_takeover_sessions(takeover_events, hi)
    # F5.1: state_sample 点级轨迹按会话归位（抽样降密进 wire，全量留包内）。
    attach_takeover_samples(sessions, takeover_trajectory)
    # 先夹回 [started, ended] 再合并重叠区间：会话记帐跨 run 边界的时钟毛刺
    # 不外溢成越界段。
    clamped = []
    for session in sessions:
        start = max(started_ms, min(hi, session["start_ms"]))
        end = max(start, min(hi, session["end_ms"]))
        clamped.append((start, end, session))
    clamped.sort(key=lambda item: (item[0], item[1]))
    merged = []
    for start, end, session in clamped:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
            merged[-1][2].append(session)
        else:
            merged.append([start, end, [session]])

    actions = []
    manual_spans = []
    replay_spans = []
    negated_regions = []
    for start, end, members in merged:
        single = members[0] if len(members) == 1 else None
        fork = _fork_of(single) if single else None
        if single and fork is not None:
            # F8 三分段：回放能走「受理→回放调整→遥操投入」——scrub 期与交接
            # 悬停期机械臂在搬运旧轨迹（非人工数据），不再并入人工段。
            # 黄段起点 = 遥操投入（takeover_active；防御性 max 确认钟——异常
            # 时钟序里 active 早于 confirmed 时人工不可能比确认更早）。
            active = single.get("active_ms")
            confirmed = single.get("confirmed_ms")
            manual_start = (max(active, confirmed)
                            if active is not None and confirmed is not None
                            else None)
            if manual_start is not None:
                manual_start = max(start, min(end, manual_start))
            else:
                # 确认后遥操未投入（接管失败/run 结束于交接中）：全程回放
                # 调整段承接结局，没有人工段可画。
                manual_start = end
            # F14 modal 等理由段（2026-09 现场指正）：理由必填**且非并行**时，
            # 接管受理后先弹理由窗——「想/说/写理由」这段时间既非回放调整也
            # 非人工操控，应独立成「人工处理」段；提交后才进回放调整（scrub）
            # → 确认 → 交权遥操。判定走数据自适应：理由提交不晚于任何 scrub
            # 交互（axis 首行）= modal 串行形态 → 拆出 [受理, 理由提交]；
            # parallel / 事后补录（scrub 在先或理由晚到）→ 不拆，全部留在
            # 回放调整段（那段时间的主体活动确实是 scrub）。
            cut = start
            reason_ms = single.get("reason_ms")
            first_scrub = single["axis"][0][0] if single["axis"] else None
            if (reason_ms is not None and start < reason_ms < manual_start
                    and (first_scrub is None or reason_ms <= first_scrub)):
                replay_spans.append((start, reason_ms))
                actions.append(_action_shape(
                    start, reason_ms, "handoff", "人工处理",
                    _handoff_detail(single, start, reason_ms,
                                    awaited_reason=True),
                    session_id=single["session_id"],
                    source=single.get("source"),
                    pressed_ms=single.get("pressed_ms"),
                    handoff_kind="reason"))
                cut = reason_ms
            if cut < manual_start:
                replay_spans.append((cut, manual_start))
                actions.append(_action_shape(
                    cut, manual_start, "replay", "回放调整",
                    _replay_phase_detail(
                        single, cut, manual_start, fork,
                        include_result=manual_start >= end),
                    session_id=single["session_id"],
                    source=single.get("source"),
                    result=(None if manual_start < end
                            else single.get("result")),
                    active_at_ms=single.get("active_ms"),
                    pressed_ms=single.get("pressed_ms"),
                    fork=fork))
            if manual_start < end:
                manual_spans.append((manual_start, end))
                actions.append(_action_shape(
                    manual_start, end, "manual", "人工接管",
                    _manual_detail(members, span_start=manual_start,
                                   span_end=end),
                    session_id=single["session_id"],
                    source=single.get("source"),
                    result=single.get("result"),
                    # 交权耗时（handoff_ms=受理→交权）**不下发到人工段**：
                    # 人工段起点 manual_start = max(active, confirmed) 已在
                    # 交权之后，受理→交权的悬停等待完整落在前置回放调整段
                    # [requested, manual_start] 内（该段 detail 已含「交权
                    # Xs」）。挂到人工段会让前端从段头再切一遍 handoff——
                    # 切掉的是真实遥操，handoff ≥ 段长时整段被连贯动作吞掉。
                    # （无 fork 的整段人工分支段从 requested 起、悬停在段内，
                    # handoff 切分正确，那边照常下发。）
                    handoff_ms=None,
                    active_at_ms=single.get("active_ms"),
                    # 按键→受理滞后属于回放调整段（受理时刻在那边），人工段
                    # 起点已是遥操投入，滞后对本段无意义。
                    samples=single.get("samples"),
                    sample_total=single.get("sample_total") or None))
            # 被否定区 = [回退点墙钟, 接管受理]：这段模型执行物理上发生过但
            # 被回退决策作废。锚点缺失（旧包无 trajectory.jsonl）则不额外
            # 标定——宁缺勿假，回放调整段本身已覆盖「非人工」语义。
            anchor = rollback_anchor_ms(single, command_trajectory)
            if anchor is not None and anchor < start:
                negated_regions.append((anchor, start))
            continue
        # 无 fork 会话（未走回放确认）：**只有真的等过接管理由**时，[受理, 交权]
        # 才是「人工处理」阶段——操作员在弹窗里想/说/写理由，机械臂原地悬停，
        # 不是人工操控数据（与三分段里的回放调整段同属非人工区间，连贯动作一并
        # 剪掉）；人工段从遥操投入起。
        #
        # 理由必填关（缺省）且未开接管回放时，点接管就是**直接接管**：受理→交权
        # 之间只剩运动环收手 + 厂商遥操拉起的机械空档，**不存在人工处理阶段**
        # （2026-09 现场指正：此前每个直接接管的人工段前都凭空多出一小段「人工
        # 处理」，连贯动作把它当非人工数据剪掉，而那段里还压着在飞模型 chunk 的
        # 收手轨迹——位置轨与视频截帧就此整段错位）。这种会话整段按一次人工接管
        # 呈现：受理即接管（交权耗时仍在 detail 的「交权 Xs」里如实可读）。
        #
        # active 缺失（旧档/异常会话）→ 整段人工（一等兜底）；多会话合并段
        # （字段逐会话不同）同样整段承接，不逐会话拆。
        single_active = (single or {}).get("active_ms")
        handoff_end = (
            single_active
            if (single is not None and isinstance(single_active, int)
                and start < single_active < end
                and _awaited_reason(single))
            else None)
        manual_begin = start
        if handoff_end is not None:
            replay_spans.append((start, handoff_end))
            actions.append(_action_shape(
                start, handoff_end, "handoff", "人工处理",
                _handoff_detail(single, start, handoff_end, awaited_reason=True),
                session_id=single["session_id"],
                source=single.get("source"),
                pressed_ms=single.get("pressed_ms"),
                # 加性 wire 键：本段确实是「等接管理由」。直接接管的机械空档
                # 不再出段，前端也不会再凭 handoff_ms 猜出一个阶段来。
                handoff_kind="reason"))
            manual_begin = handoff_end
        manual_spans.append((manual_begin, end))
        # 人工段：结构化字段（session/source/result/fork）直通；交权耗时
        # （handoff_ms=受理→交权）不再下发到人工段——它完整落在交接段
        # [受理, 交权] 内（交接段 detail 已含悬停秒数），挂到人工段会让前端
        # 从遥操段头再切一遍（同三分段那次错位）。直接接管（无交接段）时这段
        # 从受理起，交权耗时由 detail 的「交权 Xs」呈现，同样不挂 handoff_ms。
        actions.append(_action_shape(
            manual_begin, end, "manual", "人工接管",
            _manual_detail(members,
                           span_start=(manual_begin if handoff_end is not None
                                       else None),
                           span_end=None),
            session_id=single["session_id"] if single else None,
            source=(single or {}).get("source"),
            result=(single or {}).get("result"),
            handoff_ms=None,
            active_at_ms=(single or {}).get("active_ms"),
            pressed_ms=((single or {}).get("pressed_ms")
                        if handoff_end is None else None),
            fork=fork,
            samples=(single or {}).get("samples"),
            sample_total=(single or {}).get("sample_total") or None))

    # 二次（及更晚）接管的被否定区可能罩住**前一次接管的人工段**（全段可回
    # 放：游标拨回进人工遥操、那段操控随侧枝一并作废）——切开打
    # rolled_back 标，回看里有虚线「已否定」块、连贯动作不计入这段。
    actions = _split_manual_rolled_back(actions, negated_regions)

    # 模型段：有逐拍执行窗口按真实窗口出段——**cycle 分块，每拍一块**（拍间
    # 推理间隔如实留缝；被人工段剪开的残片各成一块，同拍号分居接管段两侧）。
    # 无窗口数据（旧 run 的 vla.log 无 elapsed_s/cycle_ms 字段、或缺日志）
    # 退回 [started, ended] 减人工段的补区间单段。人工段不切分——遥操动作
    # 完全连续、无拍结构，会话区间即整块。
    # F8: 回放调整段同样剪出（接管期运动环停摆一般无 cycle 行，裁剪只是防御）；
    # 剪完的残片再按被否定区打 rolled_back 标——那段执行物理上发生过、但被
    # 接管回放决策作废，前端以回退虚线呈现。
    windows = _clip_windows_out(
        vla_cycle_windows(vla_events, started_ms, robot_rpc_events,
                          command_trajectory),
        manual_spans + replay_spans)
    # 帧身份（2026-09）：cycle → 本拍观测 front 头戳（vla.log obs_front_ts_unix_ms）。
    cycle_obs_frames = _cycle_obs_frames(vla_events)
    # 物理 RTC 会话（2026-11）：cycle → stream session_id。合并带据此拒绝跨
    # stop→restart 的新会话拼接（无 session_id 的旧档两两 None，保持旧规则）。
    cycle_sessions = _rtc_cycle_sessions(vla_events)
    inference_urls = _inference_service_urls(robot_rpc_events)
    chunk_urls = _chunk_service_urls(vla_events, inference_urls)
    # 钳到呈现终点 [started, hi]：视频 cap 比 run 记账尾早时，cycle 窗口不得
    # 越出刻度尺右缘（elapsed_s 覆盖到停拍/回零收尾，呈现终点只到画面播完处）。
    windows = [
        (max(started_ms, min(hi, w_start)), max(started_ms, min(hi, w_end)),
         c, t)
        for w_start, w_end, c, t in windows]
    windows = [w for w in windows if w[0] < w[1]]
    windows = _split_rolled_back(windows, negated_regions)
    if windows:
        # 合计取非 final 行数与 final cycles 的大者：被抢占拍（cycle_preempted
        # 不计入 cycles_total）同样是执行过的拍——窗口路径按拍段呈现，文本
        # 总不能写得比已呈现的最大拍号小（run-987295c21913：1–7 拍 + 合计
        # 6 拍 的自矛盾）。
        total = max(cycles_total or 0, final_cycles or 0) or None
        # cycle 分块：每拍一块、块标题即拍号（label=cycle N），拍间推理
        # 间隔如实留缝。模型运动天然以拍为单位推进——合并成大段反而把
        # 真实的块间结构抹平（旧实现 <300ms 间隙合并成「cycle a–b」段）。
        # timing 徽标（F3.8）：measured=底层命令墙钟直读，estimated=锚点
        # 推算——回看里真/推算可辨。
        failed_attempts = _failed_attempt_windows(vla_events, robot_rpc_events)
        # 估算窗口对齐（现场 run-a0c1857660d4 指正：cycle 块盖住静止画面）：
        # 起点取「≥ 本拍估算起点、且 ≥ 上一拍对齐收尾」的第一个实测运动样本，
        # 收尾用 robot_rpc 的真实执行收边墙钟；数量对不上（老档/无 rpc）就
        # 保持原估算，不发明时间。
        moving_times = _motion_moving_times(motion_points, start_ms=started_ms,
                                            end_ms=hi)
        rpc_ends = sorted(
            stamp for stamp in (_int_or_none(ev.get("timestamp_unix_ms"))
                                for ev in (robot_rpc_events or [])
                                if ev.get("event") == "vla_execute_end")
            if stamp)
        window_notes = ["" for _ in windows]
        if moving_times and len(rpc_ends) == len(windows):
            aligned = []
            floor = started_ms
            for index, (ws, we, cycle, timing, rolled) in enumerate(windows):
                note = ""
                if timing != "measured":
                    we = max(ws, min(hi, rpc_ends[index]))
                    moving = _first_motion_at_or_after(
                        moving_times, max(ws, floor), we - 150)
                    if moving is not None:
                        ws, note = moving, "；起点按实测运动段对齐"
                    else:
                        ws = max(ws, floor)
                aligned.append((ws, we, cycle, timing, rolled))
                window_notes[index] = note
                floor = we
            windows = aligned
        for index, (win_start, win_end, cycle, timing, rolled) in enumerate(windows):
            aligned_note = window_notes[index]
            detail = f"模型执行：cycle {cycle}（{'实测' if timing == 'measured' else '推算'}窗口{aligned_note}）"
            if total:
                detail += f"；vla.log 全 run 合计 {total} 拍"
            if sessions:
                detail += f"（期间人工接管 {len(sessions)} 次）"
            if rolled:
                detail += "；后被接管回放否定（回滚分叉点之后，物理走过但已作废）"
            actions.append(_action_shape(
                win_start, win_end, "model", f"cycle {cycle}", detail,
                cycles=1, timing=timing,
                rtc_cycle=cycle,
                rtc_session_id=cycle_sessions.get(cycle),
                vla_uri=chunk_urls.get(cycle),
                rolled_back=True if rolled else None,
                # 帧身份（2026-09）：本拍观测的 front 头戳——模型执行的运动帧
                # 与录制样本/判定帧按同一口径对齐的材料。
                obs_frame_ms=cycle_obs_frames.get(cycle)))
        # 失败/中止的执行尝试也出块（错误原因进 detail，前端画红色虚线）：
        # 波形里看得见的真实运动必须在运动轨上找得到对应块。
        for fail_start, fail_end, fail_cycle, fail_error, inference_request in failed_attempts:
            moving = _first_motion_at_or_after(moving_times, fail_start,
                                               fail_end - 150)
            if moving is not None:
                fail_start = moving
            fail_start = max(started_ms, min(hi, fail_start))
            fail_end = max(started_ms, min(hi, fail_end))
            if fail_end <= fail_start:
                continue
            fail_label = (f"cycle {fail_cycle} · 失败"
                          if fail_cycle is not None else "执行失败")
            fail_detail = (f"模型执行失败/中止：{fail_error}" if fail_error
                           else "模型执行失败/中止（无错误信息）")
            actions.append(_action_shape(
                fail_start, fail_end, "model", fail_label, fail_detail,
                failed=True, error=fail_error or None,
                vla_uri=inference_urls.get(inference_request)))
        actions.sort(key=lambda action: action["start_ms"])
        actions = _merge_rtc_continuous_actions(actions, vla_events)
        return _align_rtc_bands_to_motion(actions, motion_points, hi)

    model_spans = []
    cursor = started_ms
    for start, end in sorted(manual_spans + replay_spans):
        if cursor < start:
            model_spans.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < hi:
        model_spans.append((cursor, hi))
    # 补区间路径同样标定被否定区（无窗口数据的旧 run 也能呈现「这段被作废」）。
    model_pieces = _split_rolled_back(
        [(start, end, None, None) for start, end in model_spans],
        negated_regions)

    if cycles_total or final_cycles:
        # 合计优先用非 final 行数；只有 final 帧（行数为 0）时用 final cycles。
        total = cycles_total or final_cycles
        model_detail = f"模型执行：vla.log 周期合计 {total} 拍"
    else:
        model_detail = "模型执行（无 vla.log 周期数据）"
    if sessions:
        model_detail += f"（期间人工接管 {len(sessions)} 次）"
    for index, (start, end, _, _, rolled) in enumerate(model_pieces):
        # cycles（final cycles 权威总拍数）只落首个模型段：拍数是 run 级合计，
        # 逐段重复会让前端误加；后续段 cycles=null、合计进 detail 文本。
        detail = model_detail + (
            "；后被接管回放否定（回滚分叉点之后，物理走过但已作废）"
            if rolled else "")
        actions.append(_action_shape(
            start, end, "model", "模型执行", detail,
            cycles=final_cycles if index == 0 else None,
            rolled_back=True if rolled else None))
    actions.sort(key=lambda action: action["start_ms"])
    return actions


# ---------------------------------------------------------------------------
# 视频对齐锚点 + 顶层组装
# ---------------------------------------------------------------------------

def video_anchors(manifest, state):
    """录制包 manifest/state → (videos, video_t0_ms, samples 列表)。

    manifest.videos 原样透传（_make_recording_videos 的形状即契约形状）；
    video_t0_ms = 首个样本的 timestamp_unix_ms——前端 seek 秒数 =
    (at_ms - (video_t0_ms ?? started_at_unix_ms)) / 1000。无包/未勾选录制 →
    ({}, None, [])。F4 起返回完整样本列表（判定帧绑定的材料：逐样本头戳 +
    md5）；wire 上的 samples 字段仍是其长度（v2 契约不变；F6 起另有
    frame_samples 逐帧表——ts+包内样本目录名，帧级步进/帧样本轨的索引）。"""
    videos = {}
    if isinstance(manifest, dict) and isinstance(manifest.get("videos"), dict):
        videos = manifest["videos"]
    samples = []
    if isinstance(state, dict) and isinstance(state.get("samples"), list):
        samples = [s for s in state["samples"] if isinstance(s, dict)]
    t0 = None
    for sample in samples:
        ts = _int_or_none(sample.get("timestamp_unix_ms"))
        if ts is not None:
            t0 = ts
            break
    # VFR 包（placement=vfr，2026-10-26）：mp4 的 0s 就是**首帧样本时刻**，
    # 前端 seek = (at_ms − t0)/1000 严格成立；CFR 包沿用's首样本时刻作锚
    # （帧 i 播放于 t0 + i/fps，两种摆位同一锚，旧包不受影响）。
    for meta in videos.values():
        if not isinstance(meta, dict):
            continue
        if str(meta.get("placement") or "") == "vfr":
            vfr_t0 = _int_or_none(meta.get("t0_unix_ms"))
            if vfr_t0 is not None:
                t0 = vfr_t0
            break
    return videos, t0, samples


# F6 帧表的降密上限：10Hz × 30min = 18000 点即 800KB+ JSON；帧表只是定位
# 索引（帧级步进 + 帧样本轨刻度），超长 run 均匀抽样后单步粒度变粗（数秒一
# 帧），连续回放仍有 mp4，可接受。
_FRAME_SAMPLE_CAP = 20000


def _frame_sample_table(samples):
    """state.json samples[] → 帧级回放索引 [{at_ms, name}]（F6）。

    at_ms = 样本目录时间戳（采集完成墙钟 C3，与视频槽位摆位同一钟）；
    name = 包内样本目录名（frames/<name>/camera_*.jpg）。绑定材料（头戳/md5）
    不进帧表——它们已按事件消费进 watcher 点的 video_frame/binding_skew_ms。"""
    rows = []
    for sample in samples or []:
        ts = _int_or_none(sample.get("timestamp_unix_ms"))
        path = sample.get("path")
        if ts is None or not isinstance(path, str):
            continue
        # state.json 的 path 形如 "frames/sample-<ts>-<seq>"：取末段做目录名；
        # 末段仍带分隔符/.. 的（异常档）跳过——目录名要与帧资产路由的白名单
        # （recordings._SAMPLE_DIR_RE）同一形状。
        name = path.rstrip("/").rsplit("/", 1)[-1]
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            continue
        rows.append({"at_ms": ts, "name": name})
    rows.sort(key=lambda row: row["at_ms"])
    if len(rows) > _FRAME_SAMPLE_CAP:
        stride = max(1, -(-len(rows) // _FRAME_SAMPLE_CAP))  # ceil
        rows = rows[::stride]
    return rows


def _action_timing_counts(action):
    """单个 action 的 (实测数, 推算数)，按拍计数。

    RTC 连续带用 timing_counts 报带内每拍成色（18 实测 + 1 推算）；普通
    cycle 段一拍一块，按自身 timing 记 1。mixed 本身不落 0/0——带内计数
    必须能解释全部拍，缺失时才退回 action 级 timing。"""
    counts = action.get("timing_counts")
    if isinstance(counts, dict):
        measured = _int_or_none(counts.get("measured")) or 0
        estimated = _int_or_none(counts.get("estimated")) or 0
        if measured or estimated:
            return measured, estimated
    timing = action.get("timing")
    if timing == "measured":
        return 1, 0
    if timing == "estimated":
        return 0, 1
    return 0, 0


def _alignment_report(*, videos, video_t0_ms, start_ms, samples, actions,
                      motion, robot_rpc_events, vla_events, skip_ranges=None):
    """回放时间对齐自检：每条轨道用的是什么钟、可验证误差多大。

    输出（恒在键，旧包也能算）：
      clock      各轨道的时间基准一句话：源/接收时钟、回放坐标、实测/推算；
      video      VFR 包：placement、源时间戳间隔（max_gap_ms/source_max_gap_ms）
                 与压缩播放轴上可播放间隔（playable_max_gap_ms；仅
                 time_axis=compressed）；CFR 包按 frames/fps 等距近似；
      actions    成功拍里 measured（底层命令下发时钟直读）与 estimated（推算）
                 计数；RTC 连续带按带内逐拍 timing_counts 统计（mixed 带不会
                 再把实测拍误算成推算），并另给 rtc_measured_cycles /
                 rtc_estimated_cycles；
      residual_ms 用 frame_sample_ms 与 frame_time_ms 的差值分布估算「相机头戳
                到采样落盘」的链路延迟（不是误差，是两个物理事件差）。

    源时间戳与播放坐标必须分开报：压缩剪窗包的 frame_sample_ms 仍是墙钟源
    时间，pause 等空窗可以被剪掉；max_gap_ms 因此可能很大，而视频里实际只有
    邻帧间隔。旧 VFR 包（无 time_axis=compressed）保留墙钟 PTS，不做二次压缩。
    """
    clock = {
        "events": ("事件/系统日志：各子系统自己的源时钟（日志写入时通常为"
                   " time.time()；接收链路为平台接收时间），未做跨设备硬件对齐"),
        "motion": ("运动/执行：轨迹点/命令下发时戳所在的源时钟（各拍各自记录），"
                   "不是统一硬件时钟"),
        "video": "",
        "actions": "",
    }
    video_block = {}
    t0 = video_t0_ms
    vfr_axes = []
    for camera, meta in (videos or {}).items():
        if not isinstance(meta, dict):
            continue
        placement = str(meta.get("placement") or "")
        axis = str(meta.get("time_axis") or "")
        stamps = meta.get("frame_sample_ms")
        stamps = stamps if isinstance(stamps, list) else []
        gaps = [b - a for a, b in zip(stamps, stamps[1:])
                if isinstance(a, int) and isinstance(b, int) and b > a]
        frames = _int_or_none(meta.get("frames"))
        fps = _float_or_none(meta.get("fps"))
        # 源时间戳间隔：保留原始抽样/暂停事实，不能拿去解释 mp4 的播放间隔。
        source_max_gap = max(gaps) if gaps else None
        playable_max_gap = None
        if placement == "vfr":
            vfr_axes.append(axis)
            # 只有声明压缩播放轴的包才把源时间戳压到剪窗后的播放坐标；旧包
            # 的 PTS 本来就是墙钟轴（见 build_timeline 的 skip_ranges 退路）。
            if axis == "compressed" and stamps:
                base = _int_or_none(meta.get("t0_unix_ms"))
                if base is None:
                    base = t0
                if base is not None:
                    play_stamps = (
                        [_compress_video_ms(stamp, base, skip_ranges)
                         for stamp in stamps if isinstance(stamp, int)]
                        if skip_ranges else
                        [stamp for stamp in stamps if isinstance(stamp, int)])
                    play_gaps = [b - a for a, b in zip(play_stamps, play_stamps[1:])
                                 if b > a]
                    playable_max_gap = max(play_gaps) if play_gaps else None
        video_block[camera] = {
            "placement": placement or "unspecified",
            "time_axis": axis or "unspecified",
            "frames": frames,
            "fps": round(fps, 3) if fps else None,
            # max_gap_ms 保留旧名（源时间戳间隔），另给显式别名与新播放间隔。
            "max_gap_ms": source_max_gap,
            "source_max_gap_ms": source_max_gap,
            "playable_max_gap_ms": playable_max_gap,
            "median_gap_ms": (sorted(gaps)[len(gaps) // 2] if gaps else None),
        }
        # 多路可能混合压缩/墙钟轴：VFR 的 clock["video"] 汇总后再写。
        if placement != "vfr" and not clock["video"]:
            drift = 0.0
            if frames and fps and len(stamps) >= 2:
                # CFR 把每帧固定按 1/fps 播放：真实时刻展开后与等距播放轴的
                # 最大偏差就是这条视频的累积漂移（最大而不是末帧差——中途
                # 抖动会来回抵消，取端点会低估）。
                first = _int_or_none(stamps[0])
                if first is not None:
                    worst = 0.0
                    for index, stamp in enumerate(stamps):
                        value = _int_or_none(stamp)
                        if value is None:
                            continue
                        drift_offset = (value - first) - index * 1000.0 / fps
                        worst = max(worst, abs(drift_offset))
                    drift = worst
            clock["video"] = ("CFR：帧 i 播放在回放坐标 t0 + i/fps（等距近似）"
                              f"，本包实测最大累积漂移 ≈ {drift:.0f}ms")
            video_block[camera]["drift_ms"] = round(drift)
    if vfr_axes:
        if any(axis == "compressed" for axis in vfr_axes):
            clock["video"] = (
                "VFR：播放坐标按归档采样/接收时刻定位；声明剪窗的包使用压缩"
                "播放轴（不是墙钟），未声明的旧包保留墙钟帧时基。WHEP 时间为"
                "平台接收时间；设备状态可能使用另一时钟，不保证硬件曝光同步"
                "或端到端零延迟。")
        else:
            clock["video"] = (
                "VFR：帧按归档采样/接收时刻定位；旧包保留墙钟帧时基（未做剪窗"
                "压缩）。WHEP 时间为平台接收时间；设备状态可能使用另一时钟，"
                "不保证硬件曝光同步或端到端零延迟。")
    measured = sum(_action_timing_counts(action)[0] for action in actions or [])
    estimated = sum(_action_timing_counts(action)[1] for action in actions or [])
    failed = sum(1 for action in actions or [] if action.get("failed"))
    rtc_actions = [action for action in actions or [] if action.get("rtc_continuous")]
    if rtc_actions:
        # 逐拍计数覆盖全部 RTC model 动作，包括因真实停顿而没并进带的单拍
        # （否则 13 拍带 + 1 拍独立估算会报出 rtc_estimated_cycles=0）。
        rtc_cycle_actions = [
            action for action in actions or []
            if action.get("rtc_cycle") is not None] or rtc_actions
        rtc_cycles = sum(int(action.get("cycles") or 0)
                         for action in rtc_cycle_actions)
        rtc_handoffs = sum(int(action.get("rtc_handoffs") or 0) for action in rtc_actions)
        rtc_measured = sum(_action_timing_counts(action)[0]
                           for action in rtc_cycle_actions)
        rtc_estimated = sum(_action_timing_counts(action)[1]
                            for action in rtc_cycle_actions)
        if rtc_measured and rtc_estimated:
            provenance = (f"窗口来源 {rtc_measured} 拍实测命令墙钟 + "
                          f"{rtc_estimated} 拍推算（不是实测）")
        elif rtc_measured:
            provenance = f"窗口来源 {rtc_measured} 拍均为实测命令墙钟"
        else:
            provenance = "窗口按 vla.log 推算（estimated），不是逐命令实测窗口"
        clock["actions"] = (
            f"RTC 连续执行：{rtc_cycles} 拍、{rtc_handoffs} 次 chunk 交接；"
            f"{provenance}")
        action_timing = {
            "measured": measured, "estimated": estimated, "failed": failed,
            "rtc_cycles": rtc_cycles, "rtc_handoffs": rtc_handoffs,
            "rtc_measured_cycles": rtc_measured,
            "rtc_estimated_cycles": rtc_estimated,
        }
    else:
        clock["actions"] = (
            f"成功拍 {measured} 个为命令下发时钟实测（measured）、"
            f"{estimated} 个为推算（estimated，不是实测）；失败/中止拍 {failed} 个")
        action_timing = {"measured": measured, "estimated": estimated, "failed": failed}
    # 相机帧时刻 vs 样本时刻的差（不是误差：两个不同的物理/记账事件之差）。
    # 取绝对值报幅度：gRPC 包是「帧时刻 < 样本(读取)时刻」，WHEP 包的样本时刻取
    # 同拍最早一路，前视帧可能比样本还晚——带符号看会读成"负延迟"，幅度才是要看的。
    residual = None
    for meta in (videos or {}).values():
        if not isinstance(meta, dict):
            continue
        stamp_rows = meta.get("frame_time_ms")
        sample_rows = meta.get("frame_sample_ms")
        if not isinstance(stamp_rows, list) or not isinstance(sample_rows, list):
            continue
        deltas = [abs(s - f) for f, s in zip(stamp_rows, sample_rows)
                  if isinstance(f, int) and isinstance(s, int)]
        if deltas:
            deltas.sort()
            residual = {
                "samples": len(deltas),
                "median_ms": deltas[len(deltas) // 2],
                "max_ms": deltas[-1],
                "note": ("相机帧时刻 → 样本时刻之差（两个物理事件，不是误差）："
                         "gRPC 包≈采集链路延迟（实测中位 38ms）；"
                         "WHEP 包样本时刻取同拍最早一路的采集时刻，"
                         "这里≈同拍三路相位差（实测中位约 10ms）"),
            }
            break
    motion_points = (motion or {}).get("points") or []
    return {
        "clock": clock,
        "video": video_block,
        "samples": len(samples or []),
        "motion_points": len(motion_points),
        "rpc_events": len(robot_rpc_events or []),
        "vla_events": len(vla_events or []),
        "action_timing": action_timing,
        "camera_link_delay": residual,
        "t0_unix_ms": t0,
    }


def _video_end_ms(videos, video_t0_ms, skip_ranges=None):
    """带视频录制包的可呈现终点 = video_t0 + 最长一路的 帧数/fps（毫秒）。

    run.json 的 ended_at 是记账收尾时刻（停流/编码/打包/落 run_meta 的空隙
    全在里面），比画面能播到的位置晚——直接拿它当时间轴右缘，画面播完后
    凭白多出一段死了的尾巴，指令块还被摊薄（事故 run-3daef1b74e32：50.7s
    的时间轴里 32.4s 画面就播完，剩下 18s 只见一条巨长的未执行「5.」块）。
    未勾选录制/无录制包 → None（无视频锚，轨道理照 run 边界）。

    剪集包（record_skip 剪出空窗口后）：frames/fps 是**压缩后**的呈现时长，
    墙钟终点要把剪掉的跨度加回来（_expand_video_ms），否则时间轴右缘缩到
    实际画面还在播的位置之前。VFR 的 frame_sample_ms 则是原始墙钟，
    最后一个样本本身已给出内容终点，不再展开剪集。"""
    if video_t0_ms is None:
        return None
    best_s = 0.0
    source_ends = []
    for meta in (videos or {}).values():
        if not isinstance(meta, dict):
            continue
        frames = _float_or_none(meta.get("frames"))
        fps = _float_or_none(meta.get("fps"))
        if str(meta.get("placement") or "") == "vfr":
            # VFR：呈现时长 = 末帧样本时刻 − 首帧样本时刻（逐帧真实时长之和），
            # 不再用 frames/fps 的等距近似。
            stamps = meta.get("frame_sample_ms")
            if isinstance(stamps, list) and len(stamps) >= 2:
                try:
                    first = _int_or_none(stamps[0])
                    last = _int_or_none(stamps[-1])
                    base = _int_or_none(meta.get("t0_unix_ms")) or video_t0_ms
                    if first is not None and last is not None and base is not None:
                        # These are original sample wall times, not MP4 PTS.
                        # Expanding them would add an in-video cut twice.
                        source_ends.append(last)
                        continue
                except (TypeError, ValueError):
                    pass
        if frames and fps and fps > 0:
            best_s = max(best_s, frames / fps)
    if best_s > 0:
        source_ends.append(int(round(_expand_video_ms(best_s * 1000.0, video_t0_ms,
                                                     skip_ranges))))
    return max(source_ends) if source_ends else None


def build_timeline(task_id, run_meta, watcher_events, takeover_events,
                   vla_events, mail_events, manifest, state,
                   takeover_trajectory=None, asr_markers=None, asr_used=None,
                   judge_frame_seqs=None, command_trajectory=None,
                   robot_rpc_events=None, self_inbox_events=None,
                   input_events=None, measured_trajectory=None,
                   plan_updates=None):
    """全部解析好的输入 → 时间线契约 dict（recordings._recording_timeline 的纯
    构建侧；顶层键与 v1 兼容——只加不改）。takeover_trajectory/asr_markers/
    asr_used 是 F5 新档（缺省 None=旧包无此档，对应轨道自动退空/None）。
    judge_frame_seqs = <run>/judge_frames/ 落盘 seq 集合（IO 侧扫描），透传给
    build_watcher_track——stop/mistake/candidate 等判定相关相位据此挂原图链接。
    robot_rpc_events = robot_rpc.jsonl 的 vla_* RPC 事件（带真墙钟；F11 被
    抢占 cycle 窗口实测修复的打点源）——缺省 None=旧包无该档，抢占拍窗口
    退推算。
    self_inbox_events = run 自留信箱（<run>/monitor_inbox.jsonl，Monitor 抄送
    自己的落件）——缺省 None=旧包/无监视 run 无该档，Mails 轨道退成只剩
    outbox 主发事实。
    input_events = <run>/events.jsonl 的输入类事件列表（IO 侧载入）——人工判定
    多步 run 的指令边界唯一真值（watcher 判定不带 step、邮件/台账常空）；缺省
    None=旧包无该档，指令轨道退回旧三源（可能塌成单块）。"""
    start_ms, end_ms = _run_bounds(run_meta)
    # 旧包/缺包回放允许 manifest=None；统一为空字典后再读取新 video.skip，
    # 保持旧包的空视频锚点退路，不让新增剪集字段破坏整条时间线。
    manifest = manifest if isinstance(manifest, dict) else {}
    # Independent recordings have no run.json. Keep package timestamps in
    # milliseconds so the replay uses the same capture bounds as the Brain lane.
    manifest_start = start_ms is None
    if manifest_start:
        start = manifest.get("capture_started_at_unix_ms") or manifest.get("started_at_unix_ms")
        stop = manifest.get("ended_at_unix_ms")
        if type(start) is int and start > 0:
            start_ms = start
            end_ms = stop if type(stop) is int and stop >= start_ms else None
    videos, video_t0_ms, samples = video_anchors(manifest, state)
    # 录制空窗口剪集（record_skip）：manifest.video.skip 是收割期定稿的真值
    # ——编码丢帧与这里绑帧/呈现终点/前端 seek 的压缩映射共用同一剪集。旧包
    # 无此块 → 全空（恒在键，前端不用做存在性分叉）。
    skip_block = {}
    if isinstance(manifest.get("video"), dict):
        candidate = manifest["video"].get("skip")
        if isinstance(candidate, dict):
            skip_block = candidate
    video_skip_flags = normalize_record_skip_flags(skip_block.get("flags"))
    skip_ranges = []
    for item in skip_block.get("ranges") or []:
        if not isinstance(item, dict):
            continue
        s = _int_or_none(item.get("start_ms"))
        e = _int_or_none(item.get("end_ms"))
        if s is None or e is None or e <= s:
            continue
        skip_ranges.append({
            "start_ms": s, "end_ms": e,
            "kinds": [str(kind) for kind in item.get("kinds") or []
                      if str(kind) in RECORD_SKIP_KINDS],
        })
    skip_ranges.sort(key=lambda item: (item["start_ms"], item["end_ms"]))
    # Older VFR archives dropped images but retained wall-clock PTS. Do not
    # apply a second, fictitious compression when reading those archives.
    if videos and all(v.get("placement") == "vfr" and v.get("time_axis") != "compressed"
                      for v in videos.values() if isinstance(v, dict)):
        skip_ranges = []
    skip_windows = skip_block.get("windows")
    skip_windows = skip_windows if isinstance(skip_windows, dict) else {}
    skip_frame_of = (_sample_skip_frames(samples, skip_ranges)
                     if skip_ranges else None)
    video_skip_ctx = ({"ranges": skip_ranges, "frame_of": skip_frame_of}
                      if skip_ranges else None)
    # F6 帧级回放：逐帧表（ts + 包内样本目录名）——前端帧级步进/帧样本轨的
    # 定位材料；超长 run 均匀抽样降密（帧表只是定位索引，mp4 仍是连续播放面）。
    frame_samples = _frame_sample_table(samples)
    # 呈现终点（三轨道的 hi 与契约 duration 同值——前端刻度尺右缘）：
    # 有视频锚 → 「画面能播到的位置」与 run 记账终点取早（死尾巴不摊薄轨道，
    # 见 _video_end_ms）；无视频锚照旧 run 边界。
    video_end = (None if any(v.get('time_axis') == 'simulation' for v in videos.values()
                             if isinstance(v, dict)) else
                 _video_end_ms(videos, video_t0_ms, skip_ranges=skip_ranges))
    if video_end is not None and end_ms is not None:
        present_end = min(end_ms, video_end)
    else:
        present_end = video_end if video_end is not None else end_ms
    # 帧绑定的视频锚点 (t0_ms, fps, frame_count, index_placement)：任一路有锚
    # （三路共享同一 t0/节拍的构造）即可，优先 front——video_frame 换
    # 算成 mp4 帧号、tick 级事件有 time 兜底档。
    def _anchor(cam):
        meta = videos.get(cam)
        if not isinstance(meta, dict):
            return None
        # 老包无 t0_unix_ms 键：编码锚点本就 = 首样本目录墙钟（video_t0_ms）。
        t0 = _int_or_none(meta.get("t0_unix_ms"))
        if t0 is None:
            t0 = video_t0_ms
        fps = _float_or_none(meta.get("fps"))
        frames = _int_or_none(meta.get("frames"))
        if t0 is None or not fps or not frames:
            return None
        # 第 4 位 = 摆位模式（缺键的老包 = 槽摆位）：新包帧 i ≡ 样本 i，
        # 绑帧因此可以精确到「样本序号即帧号」。
        anchor = (t0, fps, frames, str(meta.get("placement") or "") == "index")
        # 第 5 位 = 剪集上下文（record_skip 启用且有实际剪集）：槽公式压缩、
        # 序号绑帧按 frame_of 重映射（被剪样本 None）。
        if video_skip_ctx is not None:
            return anchor + (video_skip_ctx,)
        return anchor
    video_anchor = None
    for cam in ("front", "left", "right"):
        video_anchor = _anchor(cam)
        if video_anchor is not None:
            break
    watchers = build_watcher_track(
        watcher_events, start_ms, samples, judge_frame_seqs=judge_frame_seqs,
        video_anchor=video_anchor)
    # 接管点合入 watcher 轨道：接管本身即一次状态判断（这一刻人判定需要
    # 接管）——无理由/未开等效判定也恒有标注，有理由照带；等效判定已标的
    # 会话不重复。合成点走 time 兜底绑帧，与真实判定点同一排序规则。
    marks = build_takeover_marks(
        takeover_events, watchers, start_ms, present_end,
        video_anchor=video_anchor)
    if marks:
        watchers = sorted(
            watchers + marks,
            key=lambda item: (item.get("at_ms") is None,
                              item.get("at_ms") or 0))
    step_mails, result_steps, single_verdict = extract_mail_anchors(mail_events, task_id)
    instructions = build_instruction_track(
        run_meta, start_ms, present_end, watchers, step_mails, result_steps,
        single_verdict, human_end=_human_judge_step_ends(input_events))
    executed_goals = goal_execution_track(vla_events, present_end)
    if executed_goals:
        instructions = executed_goals
    instruction_changes, instruction_effective = build_instruction_change_track(
        run_meta, start_ms, present_end, watcher_events, vla_events,
        plan_updates=plan_updates)
    cycles_total, final_cycles = vla_cycle_stats(vla_events)
    # F7 波形先构建：估算执行窗口要拿实测运动段对齐（见 build_action_track）。
    motion = build_motion_series(
        command_trajectory, takeover_trajectory, measured_rows=measured_trajectory)
    actions = build_action_track(
        run_meta, start_ms, present_end, takeover_events, cycles_total,
        final_cycles, vla_events, takeover_trajectory=takeover_trajectory,
        command_trajectory=command_trajectory,
        robot_rpc_events=robot_rpc_events,
        motion_points=(motion or {}).get("points"))
    # F5.3: 语音轨（录音窗口 + 识别文本点 + 接管理由录音点）；旧包无档 →
    # 空列表（一等退路）。接管理由档案 = takeover_reasons[]，极老单条档
    # （只有 takeover_reason_latest）归一成同形列表。
    takeover_reasons = list(run_meta.get("takeover_reasons") or [])
    if not takeover_reasons and isinstance(
            run_meta.get("takeover_reason_latest"), dict):
        takeover_reasons = [run_meta["takeover_reason_latest"]]
    voice = build_voice_track(asr_markers, asr_used, start_ms, present_end,
                              takeover_reasons=takeover_reasons)
    # F12: Mails 轨道（Monitor 方案 2026-09 的邮件化交互在回放侧的投影）——
    # 每封邮件一个节点，等级（level）+ 类别（event）双维编码。
    mails = build_mail_track(mail_events, self_inbox_events, task_id)
    # F10: 无动作空闲区间（模型推理延迟、弹窗/语音输入等待、步间判定空档等）
    # ——在全量运动点上推导（抽样降密会把点距放大，这里必须走源数据）；
    # 前端「连贯动作」模式把这些段连同回退/回放调整段一并跳过。
    idle_ranges = motion_idle_ranges(
        command_trajectory, takeover_trajectory, start_ms, present_end)
    duration_s = run_meta.get("duration_s")
    if (video_end is not None or manifest_start) and start_ms is not None and present_end is not None:
        # 有视频锚：契约 duration = 呈现终点跨度（刻度尺右缘=画面播完处）；
        # run.json 的原始 duration_s/ended_at 仍在 run 目录里，可溯。
        duration_s = round(max(0, present_end - start_ms) / 1000.0, 3)
    return {"system0_id": run_meta.get("system0_id") or run_meta.get("system0"),
        "task_id": task_id,
        "duration_s": duration_s,
        "started_at_unix_ms": start_ms,
        "ended_at_unix_ms": present_end,
        "instructions": instructions,
        # Instruction-change audit (requested vs physically effective).  Both
        # keys are additive and stay present for old packages as empty lists.
        "instruction_changes": instruction_changes,
        "instruction_effective": instruction_effective,
        "actions": actions,
        "watchers": watchers,
        **({"watcher_history": [
            {"id": i, "at_ms": resolve_watcher_ms(event, {}, start_ms), "event": event}
            for i, event in enumerate(watcher_events or [])
            if event.get("source") in {"reward", "execution_monitor", "agent_monitor"}
            or event.get("phase") in {"watcher_start", "watcher_plan_applied", "watcher_stop"}
        ]} if any(e.get("source") in {"reward", "execution_monitor", "agent_monitor"}
                  for e in watcher_events or []) else {}),
        "videos": videos,
        "video_t0_ms": video_t0_ms,
        # 时间对齐自检（2026-10-26）：各轨道的「时间基准 + 误差上界 + 样本」
        # ——回放页据此证明/证伪对齐，而不是靠肉眼。
        "alignment": _alignment_report(
            videos=videos, video_t0_ms=video_t0_ms, start_ms=start_ms,
            samples=samples, actions=actions, motion=motion,
            robot_rpc_events=robot_rpc_events, vla_events=vla_events,
            skip_ranges=skip_ranges),
        "samples": len(samples),
        # F5.1/F5.3 新顶层键：恒在（旧包空值），前端不用做存在性分叉。
        "voice": voice,
        "takeover_samples": sum(
            len(action.get("samples") or []) for action in actions),
        # F6 帧级回放：逐帧表（无录制包 = 空列表，一等退路）。
        "frame_samples": frame_samples,
        # F7 运动波形轨：恒在键（无数据 None），前端不用做存在性分叉。
        "motion": motion,
        # F12 Mails 轨道：恒在键（旧包/无监视 run = 空列表），一等退路。
        "mails": mails,
        # F10 无动作空闲区间：恒在键（无数据/无空闲 = 空列表），前端「连贯
        # 动作」模式连同回放调整/已否定段一并压缩隐藏。
        "idle_ranges": idle_ranges,
        # 录制空窗口剪集（恒在键；旧包 flags 全 false / ranges 空）：前端
        # seek/抽帧的墙钟↔视频压缩映射 + 「已剪掉」呈现的资料。flags/windows
        # 是录制时的开关与分类台账，ranges 是实际进剪集的合并段。
        "video_skip": {
            **video_skip_flags,
            "ranges": skip_ranges,
            "windows": skip_windows,
        },
    }
