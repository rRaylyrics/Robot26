# -*- coding: utf-8 -*-
"""Built-in independent monitor process (``memory_lane.py``)."""
from __future__ import annotations

from typing import List

from ..context import MonitorLaunchContext


def build(ctx: MonitorLaunchContext) -> List[str]:
    monitor_params = dict(ctx.monitor_params or {})
    # 请求信封优先，顶层已由 run_request 解析为独立模型或 Brain 默认。
    mp_url = (str(monitor_params.get("vlm_base_url") or "").strip()
              or str(ctx.monitor_vlm_base_url or "").strip())
    mp_model = (str(monitor_params.get("vlm_model") or "").strip()
                or str(ctx.monitor_vlm_model or "").strip())
    # 观察节奏（多久看一次）与观察窗口（一次看多长）是两个独立的量：
    # 窗口 > 节奏就是重叠。mid_term_s 是历史键（= 节奏），interval_s 是它
    # 的新名字；mid_frames 是更早的帧数键，按 1 fps 采集折算成窗口秒数，
    # 这样老卡片/老草稿里的 mid_frames 仍然产生它当初想要的效果。
    try:
        mp_interval_s = float(monitor_params.get("interval_s")
                              or monitor_params.get("mid_term_s")
                              or ctx.mid_term_s or 10.0)
    except (TypeError, ValueError):
        mp_interval_s = 10.0
    legacy_window = None
    if monitor_params.get("mid_frames") not in (None, ""):
        try:
            legacy_window = float(int(monitor_params["mid_frames"]))
        except (TypeError, ValueError):
            legacy_window = None
    try:
        mp_window_s = float(monitor_params.get("window_s")
                            or legacy_window or max(mp_interval_s, 15.0))
    except (TypeError, ValueError):
        mp_window_s = max(mp_interval_s, 15.0)
    mp_layout = str(monitor_params.get("layout") or "grid").strip().lower()
    if mp_layout not in ("grid", "panels"):
        mp_layout = "grid"
    try:
        mp_details = int(monitor_params.get("details"))
    except (TypeError, ValueError):
        mp_details = 4
    mp_report_level = int(monitor_params.get("report_level") or 3)
    mp_alert_level = int(monitor_params.get("alert_level") or 1)
    try:
        mp_cooldown = float(monitor_params.get("alert_cooldown_s"))
    except (TypeError, ValueError):
        mp_cooldown = 60.0
    monitor_cmd = [
        ctx.python, f"{ctx.examples}/memory_lane.py",
        str(ctx.display or ctx.instruction or ctx.task),
        "--task", ctx.task or "",
        "--stop-file", ctx.stop_file,
        "--pause-file", ctx.pause_file or "",
        "--interval-s", f"{mp_interval_s:g}",
        "--window-s", f"{mp_window_s:g}",
        "--layout", mp_layout,
        "--details", str(mp_details),
    ]
    # 叙述连续性：本 run 是否让链路上的叙述互相接续（缺省关，见 plan 说明）。
    if monitor_params.get("history_continuity") is True:
        monitor_cmd += ["--history-continuity"]
    monitor_cmd += [
        "--vlm-base-url", mp_url,
        "--vlm-model", mp_model,
        "--mail-outbox", ctx.mail_outbox,
        "--brain-url", ctx.brain_url,
        "--brain-id", ctx.brain_id or "brain",
        "--task-id", ctx.task_id,
        "--instance-id", ctx.instance_id,
        "--watcher-scheme", ctx.watcher_scheme or "",
        "--output-locale", ctx.output_locale,
        # 邮件四件套：发件人昵称+通讯地址、收件人昵称、抄送自己。
        "--from-name", ctx.mail_identity_name,
        "--from-addr", ctx.mail_identity_addr,
        "--to-name", ctx.brain_id or "brain",
        "--cc-self-inbox", ctx.monitor_inbox,
        "--self-addr", ctx.mail_identity_addr,
        "--watch-rules", str(monitor_params.get("watch_rules") or ""),
        "--report-level", str(mp_report_level),
        "--alert-level", str(mp_alert_level),
        "--alert-cooldown-s", f"{mp_cooldown:g}",
    ]
    # 内置长期（2026-10 重设计）：builtin 开时监视进程自己跑压缩——每
    # long_term_midterms 段叙述压一封 tier=long 汇报邮件（监视模型三件套
    # 即其压缩通道；邮件随 cc-self 落自留信箱，watcher 判定上下文/终报
    # 读最新一封）。不开 = --no-long-lane：叙述照发、不压缩。
    if ctx.long_memory_builtin:
        try:
            mp_long_midterms = max(1, int(ctx.long_term_midterms or 3))
        except (TypeError, ValueError):
            mp_long_midterms = 3
        monitor_cmd += ["--long-term-midterms", str(mp_long_midterms)]
    else:
        monitor_cmd.append("--no-long-lane")
    # Monitor 思考自成一体（2026-10 解耦）：只读 monitor_params，不回看判定
    # 侧顶层 thinking 键；恒显式双极（同 --no-motion-judge 的 F3 模式）杀掉
    # env/顶层渗漏。thinking_mid / thinking_long 缺省 = 不发该 flag，由
    # memory_lane 端继承监视总开关。
    monitor_cmd += ["--thinking" if monitor_params.get("thinking") is True
                    else "--no-thinking"]
    if monitor_params.get("thinking_mid") is not None:
        monitor_cmd += ["--thinking-mid" if monitor_params["thinking_mid"] is True
                        else "--no-thinking-mid"]
    if monitor_params.get("thinking_long") is not None:
        monitor_cmd += ["--thinking-long" if monitor_params["thinking_long"] is True
                        else "--no-thinking-long"]
    # 监视模型密钥（与判定同款纪律）：只在有值时下发——空串会顶掉
    # memory_lane.py 的 env 兜底（VLM_MONITOR_API_KEY → VLM_WATCHER_API_KEY
    # 兼容 → CEREBELLUM_VLM_API_KEY）。
    mp_api_key = str(ctx.monitor_vlm_api_key or "").strip()
    if mp_api_key:
        monitor_cmd += ["--vlm-api-key", mp_api_key]
    return monitor_cmd
