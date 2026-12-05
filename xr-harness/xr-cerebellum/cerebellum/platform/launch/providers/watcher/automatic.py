# -*- coding: utf-8 -*-
"""Built-in automatic judge heads: Link (VLM) and rules (no model).

This is the only place that knows the argv table for ``python -m watcher``.
The host still owns admission, sentinels, files and process lifecycle; this
adapter only renders the command line, preserving the historical field order.
"""
from __future__ import annotations

import os
from typing import List

from watcher_registry import is_link_p12a

from ..context import WatcherLaunchContext


def build(ctx: WatcherLaunchContext) -> List[str]:
    display = ctx.display
    task = ctx.task
    watcher_scheme = ctx.watcher_scheme
    watcher_type = ctx.watcher_type
    rules_head = watcher_type == "rules"
    choice_head = not rules_head and is_link_p12a(ctx)
    # The automatic (vlm) head: the resident Kimi VLM judge.
    # （Guard V4/Shadow 桥接进程已整链移除，watcher_backend 恒为 kimi。）
    # 规则判定头（watcher_type=rules，2026-09）：同一 runner、同一判定
    # 管道，但不调模型——模型系 argv（vlm 三件套/thinking/记忆车道/初始帧/
    # prompt·帧落盘）一律不下发；判定节奏、滑窗确认、停机权、归位判断、
    # 指令清单与 Link 完全同留意。
    # 2026-09 拆分：判定者由 platform/watcher.py 单文件改为 platform/watcher/
    # 包（实现按关注点分模块），argv 表不变——改用 -m watcher 拉起，cwd/包目录
    # 由 PYTHONPATH 指定，因此判分者仍以 _srv().EXAMPLES 为模块搜索根。
    watcher_cmd = [
        ctx.python, "-m", "watcher", display,
        "--task", task,
        "--stop-file", ctx.stop_file,
        "--brain-url", ctx.brain_url,
        "--brain-id", ctx.brain_id,
        "--task-id", ctx.task_id,
        "--result-marker", ctx.result_marker,
        "--mail-outbox", ctx.mail_outbox,
    ]
    # Mail envelope metadata (contract §4): the judge reports its registry id and
    # the long-horizon group.
    watcher_cmd += ["--watcher-scheme", watcher_scheme or "link",
                    "--output-locale", ctx.output_locale,
                    "--group-id", ctx.group_id or ""]
    if (watcher_scheme or "link") == "link" and not rules_head:
        watcher_cmd += ["--link-prompt-profile", ctx.link_prompt_profile]
    if choice_head:
        params = ctx.watcher_params or {}
        timeout_s = params.get("wallbrain_timeout_s")
        if timeout_s not in (None, ""):
            watcher_cmd += ["--wallbrain-timeout-s", f"{float(timeout_s):g}"]
    # 数采溯源对（批次 3b）：随判定头 argv 下发（watcher/main.py 认识这两个键，
    # 不会进 parse_known_args 的丢弃桶）。
    if ctx.card_id:
        watcher_cmd += ["--card-id", ctx.card_id]
    if ctx.operator_id:
        watcher_cmd += ["--operator-id", ctx.operator_id]
    # 判定状态圈选：watcher/judge_one_mixin.py 把未启用状态降级为
    # ongoing 继续观察（不终局、不纠错），圈选范围已在 /run 校验 ⊆ 能力。
    if ctx.watcher_states:
        watcher_cmd += ["--watcher-states", ",".join(ctx.watcher_states)]
    if ctx.with_vla:
        # VLA-activity awareness: the watcher parses the loop's own log (phase
        # events / traceback tail) for its judge prompt, and folds this + the exit
        # JSON into the final mail — 'gripper never moved' gets attributed to the
        # VLA/control link instead of reading as a plain incomplete task. In
        # watcher-only mode there is no VLA to be aware of — leave it VLA-unaware.
        watcher_cmd += ["--vla-log", ctx.log_path, "--vla-exit-file", ctx.exit_path]
    watcher_cmd += ["--pause-file", ctx.pause_file]
    # 失败转接管：仅「模型驱动的运动 run + 停机权有效的 AI 判定头」下发——
    # 判定进程确认 error 时不落停止哨兵（不自动结束），改落接管请求哨兵，
    # server run 线程据此按本 run 接管设定（回放/理由门）发起人工接管。
    # enforce_stop=False（影子）时判定头本就无权停机，开关为空操作不下发。
    if ctx.takeover_on_error and ctx.with_vla and ctx.execution_scheme == "model" \
            and ctx.enforce_stop is not False:
        watcher_cmd += ["--takeover-on-error",
                        "--takeover-request-file", ctx.takeover_request_file]
    # 人工辅助哨兵：Link 与规则两个自动判定头共用同一 drop 通道（server 按
    # 本 run 的 human_assist 开关受理写入；规则头与 Link 同款，见
    # run_request / _human_assist_payload 的受理门）。
    watcher_cmd += ["--human-assist-file", ctx.human_assist_file]
    # Per-run VLM overrides: only forwarded when set — the watcher's own env
    # chain (VLM_WATCHER_* / CEREBELLUM_VLM_BASE_URL) supplies the defaults
    # (GET /config).  规则头不调模型：vlm 三件套（含保存默认合并进来的
    # 值）一律不下发，命令行诚实表达「本 run 无模型」。
    if not rules_head:
        if ctx.vlm_base_url:
            watcher_cmd += ["--vlm-base-url", ctx.vlm_base_url]
        if ctx.vlm_model:
            watcher_cmd += ["--vlm-model", ctx.vlm_model]
        if ctx.vlm_api_key:
            watcher_cmd += ["--vlm-api-key", ctx.vlm_api_key]
        if ctx.thinking and not choice_head:
            watcher_cmd += ["--thinking"]
        # 判定 lane 思考开关 — 只在显式给时下发；未给（None）由 watcher
        # 自身 env 链解析（VLM_WATCHER_THINKING_JUDGE -> 主开关），正是
        # GET /config 报的 *_default 值。思考轴只剩 judge（2026-10 车道退役）。
        # Wall Brain 的 chat 请求固定 enable_thinking=false，不下发 Link 思考轴。
        if ctx.thinking_judge is not None and not choice_head:
            watcher_cmd += ["--thinking-judge" if ctx.thinking_judge
                            else "--no-thinking-judge"]
    # 统一间隔语义 (秒):  Link judge 间隔； 0 = inherit the watcher's chain
    # (VLM_WATCHER_JUDGE_INTERVAL_S → VLM_WATCHER_JUDGE_HZ≈每2.5s).
    # /run already rejects values outside [0.1, 10]；watcher 端也会 clamp。
    if ctx.judge_interval_s:
        watcher_cmd += ["--judge-interval-s", f"{float(ctx.judge_interval_s):g}"]
    if not ctx.with_vla:
        # watcher-only has no VLA motion/settle phase; keep the explicit
        # compatibility override, whose default is now zero.
        watcher_cmd += ["--start-delay-s", f"{ctx.watcher_only_start_delay_s:g}"]
    # 记忆节奏参数已随进程内车道退役（2026-10）：观察节奏是 monitor_params
    # 的事（监视进程 argv），长期周期在内置档时随 monitor_cmd 下发——
    # watcher 自身不再有总结车道可调。
    # 滑窗投票防抖：最近 link_confirm_window 次判定（默认 5）里
    # link_confirm_n 次 IDENTICAL 终局判定即确认停 VLA；0 = watcher 自身
    # env 链（VLM_WATCHER_CONFIRM_N≈2 窗≈5）。Link 专属建制键
    # (link_confirm_n / link_confirm_window)，confirm_n 仅作兼容兜底。
    if ctx.eff_link_confirm_n:
        watcher_cmd += ["--confirm-n", str(int(ctx.eff_link_confirm_n))]
    if ctx.eff_link_confirm_window:
        watcher_cmd += ["--confirm-window", str(int(ctx.eff_link_confirm_window))]
    # 判定首帧来源（off | instruction | task）：None = watcher 自身 env 链
    # （VLM_WATCHER_JUDGE_INITIAL_FRAME）；给了就显式下发，"off" 也照发——
    # 否则显式关首帧会被 env 链的默认顶回来。规则头没有模型 prompt，初始帧
    # 概念不随（帧指纹照常在合成票里绑定 snap）。
    if choice_head:
        watcher_cmd += ["--judge-initial-frame", "instruction"]
    elif ctx.judge_initial_frame is not None and not rules_head:
        watcher_cmd += ["--judge-initial-frame", str(ctx.judge_initial_frame)]
    # 接管期间 AI 判定已整链移除（/run 显式带键 → 400）：接管就是接管，
    # watcher 接管系相位恒抑制模型判定——接管期只认人工判断。
    # 记忆层专用端点（memory_vlm_*）已随进程内车道退役（2026-10）：压缩
    # 通道 = 监视进程自己的三件套（monitor_vlm_*），watcher 不再下发。
    # watcher 进程内中期/长期总结车道整链下线（2026-10）：argv 上不再有
    # --no-mid-lane/--no-long-lane——总结线程已从代码删除，中期读 Monitor
    # 信箱，长期读桥/信箱。
    # 大脑权威长期记忆副本桥（通讯档）：与内置档独立、可并存；规则头无
    # 记忆车道，桥副本不下发。
    if ctx.long_memory_bridge and not rules_head:
        watcher_cmd += ["--long-memory-scope", ctx.memory_scope,
                        "--long-memory-dir", ctx.long_memory_root]
    # 完整判定 prompt 逐判落盘（seqNNNN_prompt.txt，纯文本 KB 级）：
    # 回放详情「模型当时被问了什么」唯一来源——process_memory/机器人
    # 状态每判一变，事后无法重构。常开，不挂图片判帧开关。
    # 规则头没有模型 prompt 可落：合成票不写 prompt 目录（目录诚实缺省）。
    if not rules_head:
        watcher_cmd += ["--judge-prompt-dir", os.path.join(
            ctx.run_dir, "judge_frames")]
    # Forensic frame dump: per-run tri-state resolved at launch (frames_on).
    # When enabled, each judge seq leaves its exact 3-camera input under
    # <run>/judge_frames/. 规则头同理不落（没有喂模型的输入帧）。
    if ctx.frames_on and not rules_head:
        watcher_cmd += ["--judge-frame-dir", os.path.join(
            ctx.run_dir, "judge_frames")]
    # 指令清单 step-sequencer（contract §4.2）：Link 判 current step、确认
    # complete 推进、确认 mistake 可触发纠错注入——全部经 plan.json 单写者通道。
    if ctx.plan_path:
        watcher_cmd += ["--plan-file", ctx.plan_path]
        if ctx.step_mail:
            watcher_cmd += ["--step-mail"]
    # Monitor 方案：监视开的 run，Link 判定上下文改读监视进程抄送自留
    # 信箱（中期唯一来源 = Monitor 邮件——进程内车道已随 mid_lane=False
    # 关）。规则头不消费中期上下文：Monitor 对它只承担对外邮件。
    if ctx.monitor_inbox and watcher_type == "vlm":
        watcher_cmd += ["--monitor-inbox", ctx.monitor_inbox]
    # 纠错（mistake → K3 纠偏）：tri-state 同停机权——None = watcher 自身
    # env 链（VLM_WATCHER_CORRECTION，默认 OFF）；0/未给 = watcher 默认。
    if ctx.correction is not None:
        watcher_cmd += ["--correction" if ctx.correction else "--no-correction"]
    if ctx.mistake_confirm_n:
        watcher_cmd += ["--mistake-confirm-n", str(int(ctx.mistake_confirm_n))]
    if ctx.correction_cycles:
        watcher_cmd += ["--correction-cycles", str(int(ctx.correction_cycles))]
    if ctx.max_corrections_per_step:
        watcher_cmd += ["--max-corrections-per-step", str(int(ctx.max_corrections_per_step))]
    # 归位判断（数采/调试快线）：开 = 判定循环每轮核对双臂关节（Link 的
    # 规则兜底 / 规则判定头的判定来源），双臂零位「离位再收回」触发时把
    # 该轮判定替换为 complete（走本有的滑窗 confirm_n 确认，节奏跟随
    # --judge-interval-s 判定道本身）。人工头不下发（不需要规则兜底）。
    if ctx.home_judge_enabled:
        watcher_cmd += ["--home-judge",
                        "--home-judge-tolerance-deg",
                        f"{float(ctx.home_judge_tolerance_deg):g}",
                        f"--home-judge-settle-s={float(ctx.home_judge_settle_s):g}"]
        # 标定的 home 球心（/home-judge/calibrate → settings 仓；米扁平表
        # 双臂末端 xyz 恒 6 元）+ 球半径。非空随开关下发 = v7 位姿球
        # 模式——以关节零位判定只出现在未标定仓。
        if ctx.home_judge_ref_pos:
            # 用 --flag=value 等号形式：球心分量可负（如 -0.0005），分开
            # 两 token 传时 argparse 把「-」开头的值当成新 flag，报
            # "expected one argument"、watcher 启动即崩（现场实锤）。
            ref_pos_csv = ",".join(f"{float(v):g}" for v in ctx.home_judge_ref_pos)
            watcher_cmd += [
                f"--home-judge-ref-pos={ref_pos_csv}",
                f"--home-judge-pos-tol-m={float(ctx.home_judge_pos_tol_m):g}"]
    # 无运动判失败（2026-10：规则判定方案的失败判定规则）：双臂持续无运动
    # 达到判定时长的判定轮换 error 票（与归位触发同一滑窗确认通道）。旗标
    # 无条件显式两极下发（2026-09-19 env 旁路修复）：请求成为唯一事实源——
    # watcher 进程本开关不读 env，容器烘 env 不能再对未请求的 run 静默生效
    # （仅规则方案能置真：Link 失败由模型判、人工头人判终局——run_request
    # 已门；timeout 等号形式仍只随启用下发）。
    if ctx.motion_judge_enabled:
        watcher_cmd += [
            "--motion-judge",
            f"--motion-judge-timeout-s={float(ctx.motion_judge_timeout_s):g}"]
    else:
        watcher_cmd += ["--no-motion-judge"]
    # Judge-stop enforcement: whether a CONFIRMED watcher verdict really stops the
    # VLA early. Tri-state like the thinking lanes — absent -> the watcher's
    # VLM_WATCHER_ENFORCE_STOP chain (default ON); explicit false ->
    # --no-enforce-stop (judge-only).
    if ctx.enforce_stop is not None:
        watcher_cmd += ["--enforce-stop" if ctx.enforce_stop else "--no-enforce-stop"]
    return watcher_cmd
