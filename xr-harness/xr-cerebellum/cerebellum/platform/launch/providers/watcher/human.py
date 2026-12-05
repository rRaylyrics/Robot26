# -*- coding: utf-8 -*-
"""Built-in human judge head (operator clicking complete/error).

No VLM process or model parameters are involved.  The host owns the verdict
sentinel and the click admission gate; this adapter only renders argv.
"""
from __future__ import annotations

from typing import List

from ..context import WatcherLaunchContext


def build(ctx: WatcherLaunchContext) -> List[str]:
    watcher_scheme = ctx.watcher_scheme
    # 人工判定 head: NO VLM at all — the judge is the operator clicking 完成/失败
    # (POST /verdict drops the verdict file; human_watcher records it and drives
    # the stop). None of the model params below apply, so they are not forwarded.
    watcher_cmd = [
        ctx.python, f"{ctx.examples}/human_watcher.py", ctx.display,
        "--task", ctx.task,
        "--stop-file", ctx.stop_file,
        "--verdict-file", ctx.verdict_file,
        "--brain-url", ctx.brain_url,
        "--brain-id", ctx.brain_id,
        "--task-id", ctx.task_id,
        "--result-marker", ctx.result_marker,
        # Keep watcher result mail on the same durable spool exposed by
        # GET /mail.  Without this explicit arg watcher/main.py falls back to
        # /tmp/cerebellum_mail.jsonl inside the container, so the brain
        # callback may succeed while the platform mail stream appears empty.
        "--mail-outbox", ctx.mail_outbox,
        "--watcher-scheme", watcher_scheme or "human",
        "--group-id", ctx.group_id or "",
    ]
    # 数采溯源对（批次 3b）：三种判定头统一 argv，终局邮件 envelope 带
    # card_id/operator_id（空 = 非数采 run，argv 不发保持命令行干净）。
    if ctx.card_id:
        watcher_cmd += ["--card-id", ctx.card_id]
    if ctx.operator_id:
        watcher_cmd += ["--operator-id", ctx.operator_id]
    # 判定状态圈选（契约公共参数，三判定头通用）：未圈选（None）= 不发，
    # 判定头按全量词表（旧语义）；人工头的运行时拒绝在 server 侧（/verdict、
    # 人工辅助 endpoint），argv 仅供判定头自证一致。
    if ctx.watcher_states:
        watcher_cmd += ["--watcher-states", ",".join(ctx.watcher_states)]
    if ctx.with_vla:
        # VLA-activity awareness — same inputs as the VLM head (below): the loop
        # log tail (phase events / cycle counts / traceback) AND the exit JSON, so
        # the human verdict's task_result mail carries the identical `vla` block.
        watcher_cmd += ["--vla-log", ctx.log_path, "--vla-exit-file", ctx.exit_path]
    watcher_cmd += ["--human-assist-file", ctx.human_assist_file]
    # Unified 停机权 (contract §4.1) — same tri-state as every other judge:
    # ON (default/env chain) the click stops the run; OFF = 影子模式, the click
    # only records the verdict and the run burns its budget.
    if ctx.enforce_stop is not None:
        watcher_cmd += ["--enforce-stop" if ctx.enforce_stop else "--no-enforce-stop"]
    # 人工连判确认（防误触）：人工键（human_confirm_n，落 confirm_n 兜底）——
    # 人工判定头与人工辅助连击共用这门（用户定调）；0/未给 = human_watcher
    # 自身默认 1（点击即确认）。
    if ctx.eff_human_confirm_n:
        watcher_cmd += ["--confirm-n", str(int(ctx.eff_human_confirm_n))]
    # 指令清单：人工判定的「完成」点击推进子步（contract §4.2 单写者=判定进程）。
    if ctx.plan_path:
        watcher_cmd += ["--plan-file", ctx.plan_path]
        if ctx.step_mail:
            watcher_cmd += ["--step-mail"]
        # 人工纠偏操作台：/correction drop → watcher 写 pending/apply/clear
        # overlay（单写者），运动环据此悬停/热切换。
        watcher_cmd += ["--correction-file", ctx.correction_file]
    return watcher_cmd
