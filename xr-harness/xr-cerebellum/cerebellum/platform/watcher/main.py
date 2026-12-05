#!/usr/bin/env python3
'''watcher CLI：参数表与入口（python3 -m watcher）。

从 watcher.py（2026-09 拆分）平移。argv 表是契约面——server 发射链按名字下发，main() 用 parse_known_args 容忍未知参数，保证新旧 server/watcher 可混跑而不必修。
'''

import argparse
import json
import os
import uuid

import home_judge
import motion_judge
from output_language import DEFAULT_OUTPUT_LOCALE, OUTPUT_LANGUAGES

from . import core
from .core import log, MAX_JUDGE_CONCURRENCY, _env_float, _judge_concurrency
from .judge_rules_mixin import RULES_JUDGE_INTERVAL_S
from .link_task import load_task
from watcher_registry import (DEFAULT_LINK_PROMPT_PROFILE, INITIAL_FRAME_MODES,
                              LINK_PROMPT_PROFILES, is_link_p12a, normalize_initial_frame)
from .watcher import Watcher
from watcher_contract import env_flag as _env_flag, env_int as _env_int

def _initial_frame_default():
    """env VLM_WATCHER_JUDGE_INITIAL_FRAME → 档位默认（旧布尔值继续接受）。"""
    try:
        return normalize_initial_frame(
            os.environ.get("VLM_WATCHER_JUDGE_INITIAL_FRAME")) or "instruction"
    except ValueError:
        return "instruction"


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("instruction", nargs="?",
                    help='task instruction, e.g. "pick up the banana and put it in the bowl"')
    ap.add_argument("--output-locale", choices=OUTPUT_LANGUAGES, default=DEFAULT_OUTPUT_LOCALE)
    ap.add_argument("--link-prompt-profile", choices=LINK_PROMPT_PROFILES,
                    default=DEFAULT_LINK_PROMPT_PROFILE)
    ap.add_argument("--robot-address", default=os.environ.get("CEREBELLUM_MOTION_ADDR", "127.0.0.1:50055"))
    ap.add_argument("--stop-file", default=os.environ.get("VLA_STOP_FILE", "/tmp/vla_stop"))
    ap.add_argument("--human-assist-file", default="", help="operator override drop for AI watcher runs")
    ap.add_argument("--pause-file", default=os.environ.get("VLA_PAUSE_FILE", ""),
                    help="pause sentinel: while it exists, judge dispatch + the summary cadence "
                         "suspend (capture keeps rolling). The VLA loop holds on the same file. "
                         "Empty = pause disabled (default).")
    # VLM endpoint chain: VLM_WATCHER_* wins, then the deployment's CEREBELLUM_VLM_*.
    # 出厂不内置任何默认值（旧硬编码网关 / kimi-k3 已移除）：下面 main() 会在
    # base-url / model 为空时直接报错退出——判定端点必须显式配置。
    ap.add_argument("--vlm-base-url",
                    default=os.environ.get("VLM_WATCHER_BASE_URL")
                    or os.environ.get("CEREBELLUM_VLM_BASE_URL")
                    or "")
    ap.add_argument("--vlm-model", default=os.environ.get("VLM_WATCHER_MODEL", ""))
    ap.add_argument("--vlm-api-key",
                    default=os.environ.get("VLM_WATCHER_API_KEY")
                    or os.environ.get("CEREBELLUM_VLM_API_KEY")
                    or "not-required")
    # wallbrain_choice：同一 watcher 生命周期内的四选一协议分支。平台按
    # watcher_scheme 下发；显式 protocol 让旧 server/手工拉起也能直达。
    ap.add_argument("--judge-protocol", choices=("json", "wallbrain_choice"),
                    default=os.environ.get("VLM_WATCHER_JUDGE_PROTOCOL", "json"),
                    help="judge response protocol: json (Link) | wallbrain_choice "
                         "(P12a ten images + four-label first token)")
    ap.add_argument("--wallbrain-timeout-s", type=float,
                    default=_env_float("VLM_WATCHER_WALLBRAIN_TIMEOUT_S", None),
                    help="optional per-request timeout for P12a choice scoring")
    # Monitor 方案（2026-09，与判定方式正交）：中期上下文改读 Monitor 监视进程
    # 的抄送自留信箱（xr-mail 信封原件）。进程内 mid/long 总结车道已整链退役
    # （2026-10）：监视开 = 读信箱，监视关 = 每次判定只看当前信息。
    ap.add_argument("--monitor-inbox", default=os.environ.get("XR_MONITOR_INBOX", ""),
                    help="Monitor 自留信箱（jsonl）；空 = 不读监视上下文，判定只看当前信息")
    ap.add_argument(
        "--start-delay-s", type=float,
        default=_env_float("VLM_WATCHER_START_DELAY_S", 0.0),
        help="seconds to wait before the first judge dispatch; default 0 so the first "
             "captured frame is judged immediately",
    )
    # --- judge pipeline (fixed-rate concurrent; default每 2.5 秒判一次) ---
    # Env chain mirrors server _judge_interval_s_default: VLM_WATCHER_JUDGE_INTERVAL_S
    # → legacy VLM_WATCHER_JUDGE_HZ → 2.5s; empty/unparsable/non-finite/≤0 = unset.
    ap.add_argument("--judge-interval-s", type=float,
                    default=_env_float("VLM_WATCHER_JUDGE_INTERVAL_S", 0.0),
                    help="seconds between judge dispatches — the统一用户面向语义（'每 N 秒判一次'）。 "
                         "0 = fall back to 1/--judge-hz (0.4 Hz 默认 = 每 2.5 秒一次)。 "
                         "Requests overlap up to --judge-concurrency; clamp [0.1, 10].")
    ap.add_argument("--judge-hz", type=float,
                    default=_env_float("VLM_WATCHER_JUDGE_HZ", 0.4),
                    help="LEGACY send rate in Hz; superseded by --judge-interval-s "
                         "(interval wins when both are supplied).")
    ap.add_argument("--judge-concurrency", type=int,
                    default=_judge_concurrency(),
                    help="max simultaneous in-flight judge calls (default/max 8). When hit, a tick "
                         "is SHED (logged), never queued — bounds load on the VLM endpoint and memory.")
    ap.add_argument("--capture-hz", type=float,
                    default=float(os.environ.get("VLM_WATCHER_CAPTURE_HZ", "30")),
                    help="capture-loop refresh rate (the single motion-service producer). "
                         "Judge dispatch reads this cache — worst-case frame age 1/hz s. "
                         "Default 30 Hz (~0.017 s mean staleness) matches the MEASURED "
                         "source camera rate (30.0 fps: docs/BINDINGS_MIGRATION.md 的 "
                         "inbound msg/s front=29.7/left=30.0/right=30.0). The old 10 Hz "
                         "default was written against a stale '~10 fps' reading — that "
                         "number came from the observation-TTL era (TTL 100ms capped "
                         "effective fetches at ~8.8 fps), not from the camera. Grabs are "
                         "local gRPC reads of the motion camera cache (~3-6 ms), so 30/s "
                         "is cheap; it halves the judgement frame's worst-case staleness "
                         "and improves exact-timestamp binding against the 30 fps "
                         "recording. The mid-term buffer stays ~1 Hz (downsampled at "
                         "append time). Clamp [0.2, 30].")
    ap.add_argument("--confirm-n", type=int,
                    default=int(os.environ.get("VLM_WATCHER_CONFIRM_N", "2")),
                    help="confirmation THRESHOLD (vote, not streak): within the last "
                         "--confirm-window judgments, this many IDENTICAL terminal verdicts "
                         "(complete or error) confirm — a contrary or ongoing judgment only "
                         "occupies a window slot, it does NOT wipe the count (default 2). "
                         "Results are counted in SEND order.")
    ap.add_argument("--confirm-window", type=int,
                    default=_env_int("VLM_WATCHER_CONFIRM_WINDOW", 5),
                    help="滑动投票窗口（次）：近 N 次判定内统计同向终局票数，默认 5"
                         "（env VLM_WATCHER_CONFIRM_WINDOW）。窗口自动不小于 --confirm-n，"
                         "上限 20。设 2 且 confirm-n=2 即退回旧的『严格连续 2 次』。")
    ap.add_argument("--judge-timeout", type=float,
                    default=float(os.environ.get("VLM_WATCHER_JUDGE_TIMEOUT", "30")),
                    help="per-judge VLM call timeout (s). Bounds how long the ordered drain can "
                         "stall waiting on one slow/older seq to return.")
    ap.add_argument("--judge-frame-dir", default=os.environ.get("VLM_WATCHER_JUDGE_FRAME_DIR", ""),
                    help="forensic opt-in: when set, dump the exact 3-camera jpg each judge seq "
                         "was fed into this directory (seqNNNN_<cam>.jpg) for dispute analysis.")
    ap.add_argument("--judge-prompt-dir", default=os.environ.get("VLM_WATCHER_JUDGE_PROMPT_DIR", ""),
                    help="when set, dump the fully-substituted judge prompt each seq was given "
                         "into this directory (seqNNNN_prompt.txt, text-only — replay prompt "
                         "inspection without pixel duplication; platform passes it even when "
                         "the image dump stays opt-in off).")
    # 判定首帧来源三档：off / instruction（每个子步开始时重锁，历史默认）/ task
    # （整条 run 的第一帧）。裸写 --judge-initial-frame 等价 instruction（旧布尔
    # true 的语义）；--no-judge-initial-frame 作为旧 BooleanOptionalAction 形态的
    # 兼容入口保留（老 server 仍会发它，收到即 off）。
    ap.add_argument("--judge-initial-frame", nargs="?", const="instruction",
                    choices=INITIAL_FRAME_MODES,
                    default=_initial_frame_default(),
                    help="reference front frame sent with every judge call: off | instruction "
                         "(re-latched at each sub-step boundary, default) | task (the very "
                         "first frame of the run). Bare flag = instruction. Judge messages "
                         "carry up to 5 images: [current front, left wrist, right wrist] + "
                         "[previous judge front, one period earlier] + [initial].")
    ap.add_argument("--no-judge-initial-frame", dest="judge_initial_frame_off",
                    action="store_true", help=argparse.SUPPRESS)
    # --- thinking channel (protocol-level; judge lane only — 2026-10 车道退役后) ---
    ap.add_argument("--thinking", action=argparse.BooleanOptionalAction,
                    default=bool(_env_flag("VLM_WATCHER_THINKING", True)),
                    help="MASTER thinking switch, default ON: the judge lane without an "
                         "explicit --thinking-judge follows this (env VLM_WATCHER_THINKING). "
                         "ON = careful judging at the default 0.4 Hz judge cadence.")
    ap.add_argument("--thinking-judge", action=argparse.BooleanOptionalAction,
                    default=_env_flag("VLM_WATCHER_THINKING_JUDGE"),
                    help="thinking for the MAIN judge lane only (default: unset -> inherit "
                         "--thinking; env VLM_WATCHER_THINKING_JUDGE). The task definition's "
                         "judge_thinking=true still forces this lane ON.")
    # --- judge-stop enforcement (does a confirmed verdict REALLY stop the VLA) ---
    ap.add_argument("--enforce-stop", action=argparse.BooleanOptionalAction,
                    default=bool(_env_flag("VLM_WATCHER_ENFORCE_STOP", True)),
                    help="whether a CONFIRMED terminal verdict (confirm_n identical in a row) "
                         "touches the stop sentinel and early-stops the VLA loop — default ON "
                         "(env VLM_WATCHER_ENFORCE_STOP). OFF = judge-only run: the watcher "
                         "still judges/logs/mails its verdict, but never stops the loop; the "
                         "run ends when the VLA burns its full cycle budget (or on /terminate).")
    # --- 失败转接管（确认 error 不停机、改走接管流程） ---
    ap.add_argument("--takeover-on-error", action=argparse.BooleanOptionalAction,
                    default=bool(_env_flag("VLM_WATCHER_TAKEOVER_ON_ERROR", False)),
                    help="失败转接管（默认 OFF，env VLM_WATCHER_TAKEOVER_ON_ERROR）：确认 error"
                         "（滑窗直判 / 纠偏超限升级）时不再 touch 停止哨兵——run 不自动结束，"
                         "改 touch --takeover-request-file 通知平台按接管设定（回放/理由门）"
                         "转入人工接管；开着回放就先等操作员回放调整再确认交权。complete 照常"
                         "终局。仅 --enforce-stop 下有意义（影子模式本就无权停机）。")
    ap.add_argument("--takeover-request-file", default="",
                    help="接管请求哨兵路径（平台 server 传入、由 server 消费后受理接管）；"
                         "空 = 失败转接管不可用，确认 error 仍按原路径停机。")
    # 接管期间 AI 判定（--judge-during-takeover / VLM_WATCHER_JUDGE_DURING_TAKEOVER）
    # 已整链移除：接管就是接管——接管系相位恒不派发新判定、在飞结果只留痕不进
    # 滑窗/纠偏/推进（_takeover_judging_suppressed），只认人工判断。
    # --- 归位判断（数采/调试快线，contract 公共） ---
    ap.add_argument("--home-judge", action=argparse.BooleanOptionalAction,
                    default=bool(_env_flag("CEREBELLUM_HOME_JUDGE", False)),
                    help="归位判断（默认 OFF）：每个判定轮（跟随 --judge-interval-s 判定节奏）"
                         "核对双臂关节零位——双臂「离位再收回」（>max(15°, 2×容差) 离位后"
                         "连续带内落稳）触发时，把该轮判定结果替换为 complete，走本有的"
                         "滑窗 confirm_n 确认通道；未触发 = 模型判定原样。complete 未圈选"
                         "/接管/物理点击优先等既有弃权门照旧适用。")
    ap.add_argument("--home-judge-tolerance-deg", type=float,
                    default=_env_float("CEREBELLUM_HOME_JUDGE_TOLERANCE_DEG",
                                       home_judge.DEFAULT_TOLERANCE_DEG),
                    help="归位判断的每关节容差（度；默认 5°）。量程/伺服抖动下"
                         "不要求绝对基准——带内都算归位；伺服轻微挪动/中间带小范围"
                         "漂移（容差↔远带）不武装离位。")
    ap.add_argument("--home-judge-ref-pos", type=str,
                    default=os.environ.get("CEREBELLUM_HOME_JUDGE_REF_POS", ""),
                    help="标定的 home 球心（米；逗号分隔扁平表：左臂末端 xyz + 右臂"
                         "末端 xyz，恒 6 元——只看位置不看朝向/夹爪）。空 = 未标定，"
                         "按关节编码器零位判定（老行为）。非空 = v7 位姿球模式，"
                         "关节容差不参与判定。来源：server /home-judge/calibrate"
                         " 标的仓内 settings，run 发车时随 --home-judge 一并下发。")
    ap.add_argument("--home-judge-pos-tol-m", type=float,
                    default=_env_float("CEREBELLUM_HOME_JUDGE_POS_TOL_M",
                                       home_judge.DEFAULT_POS_TOLERANCE_M),
                    help="归位球半径（米；默认 0.0666，仅位姿球模式生效）：双臂末端"
                         "位置离球心 ≤ 半径即归位。实机归零落地位置散布 ≤4mm，"
                         "默认 6.66cm ≈ 16× 裕量。")
    ap.add_argument("--home-judge-settle-s", type=float,
                    default=_env_float("CEREBELLUM_HOME_JUDGE_SETTLE_S",
                                       home_judge.SETTLE_S),
                    help="停留判定时长（秒；默认 1.0）：双臂连续在归位带/球内达到"
                         "本时长即判 complete——归位判断自己的判断逻辑，不跟随"
                         "宿主判定方案；换算看数按判定节奏折算，慢节奏头 ≥2 判"
                         "持续带内。≤0 视为未发（回默认）。")
    # --- 无运动判失败（2026-10 建制：规则判定方案的失败判定规则） ---
    # 开关不读 env（2026-09-19 旁路修复）：平台发车恒显式下发 --motion-judge /
    # --no-motion-judge 两极之一，请求成为唯一事实源——容器烘
    # CEREBELLUM_MOTION_JUDGE env 曾对一切 run 静默生效，与平台记录的
    # active motion_judge=false 相悖。判定时长旋钮仍保留 env 链（下发覆盖）。
    ap.add_argument("--motion-judge", action=argparse.BooleanOptionalAction,
                    default=False,
                    help="无运动判失败（默认 OFF）：每个判定轮（跟随判定节奏）核对"
                         "双臂关节——持续无运动（任一关节累计位移超 1° 记一次"
                         "运动）达到判定时长的轮把该轮判定替换为 error，走本有的"
                         "滑窗 confirm_n 确认通道；未超时 = 原判原样。error 未圈选"
                         "/接管抑制等既有弃权门照旧适用。开关不读 env——平台发车"
                         "恒显式下发 --motion-judge/--no-motion-judge 两极之一。")
    ap.add_argument("--motion-judge-timeout-s", type=float,
                    default=_env_float("CEREBELLUM_MOTION_JUDGE_TIMEOUT_S",
                                       motion_judge.DEFAULT_TIMEOUT_S),
                    help="无运动判定时长（秒；默认 10.0）：双臂连续无运动达到本"
                         "时长即判 error——无运动判失败规则自己的判断逻辑；换算"
                         "看数按判定节奏折算（规则头 0.2s/拍）且 ≥2 判。"
                         "出带/≤0 回默认。")
    # --- 指令清单 + 纠错（contract §4.2） ---
    ap.add_argument("--plan-file", default=os.environ.get("CEREBELLUM_PLAN_FILE", ""),
                    help="step-sequencer 状态文件（server 创建；本进程为单写者）。"
                         "判定目标 = plan 的 active 步；确认 complete 推进子步；空 = 单指令旧行为")
    ap.add_argument("--runtime-file", default=os.environ.get("CEREBELLUM_RUNTIME_FILE", ""),
                    help="run-local runtime_overrides.json；在下一判定/cycle边界热加载"
                         " VLM endpoint/model、cadence、thinking、状态圈选等安全字段")
    ap.add_argument("--step-mail", action=argparse.BooleanOptionalAction,
                    default=bool(_env_flag("CEREBELLUM_STEP_MAIL", False)),
                    help="逐步复核通道（默认 OFF）：每确认完成一步（非终局推进）即向大脑邮件"
                         "一封 event=task_step 非终局信（step 台账增量），大脑据此并行复核"
                         "并握否决权。fire-and-forget：投递失败不影响执行；无 plan 时无逐步"
                         "概念，本开关不产生任何邮件。")
    ap.add_argument("--correction", action=argparse.BooleanOptionalAction,
                    default=bool(_env_flag("VLM_WATCHER_CORRECTION", False)),
                    help="纠错开关（默认 OFF）：确认 mistake 后用 K3 生成一条短纠偏指令注入 "
                         "plan 执行；纠偏也按 complete/ongoing/error/mistake 递归判定，"
                         "确认 complete 后直接恢复最初原步。影子模式"
                         "（--no-enforce-stop）下即使打开也不注入——影子是纯观察者。")
    ap.add_argument("--mistake-confirm-n", type=int,
                    default=_env_int("VLM_WATCHER_MISTAKE_CONFIRM_N", 2),
                    help="mistake 的独立防抖阈值：近滑窗内 N 次同向 mistake 判定才触发纠错"
                         "（默认 2，比终局 confirm_n 响应更快；与终局共用滑窗）")
    ap.add_argument("--correction-cycles", type=int,
                    default=_env_int("VLM_WATCHER_CORRECTION_CYCLES", 5),
                    help="纠偏指令的 cycle 预算兜底：超过后清除当前临时指令并恢复原步 "
                         "（默认 5；正常情况下以确认 complete 为结束）")
    ap.add_argument("--max-corrections-per-step", type=int,
                    default=_env_int("VLM_WATCHER_MAX_CORRECTIONS_PER_STEP", 3),
                    help="同一子步允许的最大纠偏集数；用尽后再次确认 mistake 升级为 error"
                         "并邮件大脑（防纠偏死循环，默认 3）")
    ap.add_argument("--correction-rearm-n", type=int,
                    default=_env_int("VLM_WATCHER_CORRECTION_REARM_N", 3),
                    help="纠偏轮回抑制（默认 3）：episode 收口后须连判 N 次非 mistake 才允许"
                         "开新 episode（抑制期内确认 mistake 只记录不注入，防一次性判定噪声"
                         "反复触发纠偏；0/1 = 不抑制）")
    # 判据 = Link 内置的那一套（watcher/link_task.py），没有 --task-type 可选：
    # 2026-09 用户定调取消 watcher_tasks 预设层。中期/长期总结 prompt 通用且固定，
    # 在 memory_lane.py，从来不属于任务库。
    ap.add_argument("--watcher-states", default=os.environ.get("VLM_WATCHER_STATES", ""),
                    help="逗号分隔的本次启用判定状态（complete,mistake,error 的子集，"
                         "缺省 = 全量）。模型给出未启用状态一律降级 ongoing：不终局、"
                         "不推进子步、不触发纠偏——对应「该能力本次关闭」。")
    # --- cerebellum -> brain mail (result on terminal verdict; transport stubbed via spool) ---
    ap.add_argument("--mail-outbox",
                    default=os.environ.get("CEREBELLUM_MAIL_OUTBOX", "/tmp/cerebellum_mail.jsonl"),
                    help="spool file for cerebellum->brain mail (always written; the channel until brain_url is set)")
    ap.add_argument("--brain-url",
                    default=os.environ.get("CEREBELLUM_BRAIN_URL", ""),
                    help="brain inbox URL; if set, mail is also POSTed there (the real transport)")
    ap.add_argument("--instance-id",
                    default=os.environ.get("CEREBELLUM_INSTANCE_ID", "cerebellum"),
                    help="this cerebellum instance id (mail 'from')")
    ap.add_argument("--brain-id",
                    default=os.environ.get("CEREBELLUM_BRAIN_ID", "brain"),
                    help="brain/agent id to address result mail to (mail 'to')")
    ap.add_argument("--task-id",
                    default=os.environ.get("CEREBELLUM_TASK_ID", ""),
                    help="the request mail's message_id this run replies to (brain sets it; auto-generated if empty)")
    ap.add_argument("--watcher-scheme", default="link",
                    help="scheme id recorded in the task_result envelope；"
                         "rules = 规则判定头（不调模型：判定轮本地合成票，归位规则"
                         "触发换 complete；VLM 必填门豁免，默认节奏 1s/拍）")
    ap.add_argument("--group-id", default="",
                    help="optional long-horizon task group id")
    # 数采溯源对（任务卡片 × 执行人）：server 随 /run 下发（card_id 来自执行
    # 模式导入的卡片、operator_id 来自系统操作人员 ID）；空 = 非数采 run，
    # task_result envelope 整键省略（additive wire）。
    ap.add_argument("--card-id", default="",
                    help="任务卡片 ID（数采 run 的 card_id 归因；空 = 非卡片 run）")
    ap.add_argument("--operator-id", default="",
                    help="操作人员 ID（本轮执行人归因；空 = 未填 operator）")
    # 长期记忆副本（contract §分层模型）：大脑唯一写，小脑 judge 只读。
    # server 随 /run 下发（目录 <RUNS_ROOT>/long_memory/）；缺省 = 进程内长记忆。
    ap.add_argument("--long-memory-scope",
                    default=os.environ.get("CEREBELLUM_LONG_MEMORY_SCOPE", ""),
                    help="长期记忆桥 scope（root task_id）；空 = 进程内长记忆旧行为")
    ap.add_argument("--long-memory-dir",
                    default=os.environ.get("CEREBELLUM_LONG_MEMORY_DIR", ""),
                    help="长期记忆桥目录（<dir>/<scope>.txt + .meta.json）")
    ap.add_argument("--task",
                    default=os.environ.get("VLM_WATCHER_TASK_GOAL", ""),
                    help="the OVERALL task goal (context for the judge); the positional instruction is the current "
                         "L1 sub-step to judge. Empty -> falls back to the instruction (single-string task).")
    ap.add_argument("--result-marker",
                    default=os.environ.get("VLM_WATCHER_RESULT_MARKER", ""),
                    help="path to a marker file written once the task_result POST truly reaches the "
                         "brain (status=='sent'). The cerebellum checks it so its fallback mail fires "
                         "exactly when this watcher never reported. Empty = no marker (standalone runs).")
    ap.add_argument("--vla-log",
                    default=os.environ.get("VLA_LOG_FILE", ""),
                    help="this run's motion_loop stdout log; tailed for VLA activity "
                         "(phase events / cycle counts / traceback) quoted into the judge prompt "
                         "($vla_status) and the task_result mail. Empty = VLA-unaware.")
    ap.add_argument("--vla-exit-file",
                    default=os.environ.get("VLA_EXIT_FILE", ""),
                    help="cerebellum-written JSON {rc, exited_at} dropped when the VLA loop is "
                         "reaped (before the stop sentinel). Lets the mail attribute an early "
                         "end to the VLA/control link (stopped_by=vla_exit) instead of 'budget'.")
    # Contract §2.3: tolerate unknown args so an old server can drive a new watcher
    # (and vice versa) without flag-day upgrades.
    args, unknown = ap.parse_known_args()
    if unknown:
        core.log({"phase": "watcher_args_ignored", "unknown": unknown})

    if getattr(args, "judge_initial_frame_off", False):
        # 旧 server 的 --no-judge-initial-frame：显式关首帧优先于 env 链默认。
        args.judge_initial_frame = "off"

    if is_link_p12a(args):
        args.thinking = args.thinking_judge = False
        args.judge_initial_frame = "instruction"

    if not args.instruction:
        ap.error("instruction is required")

    # 规则判定头（watcher_scheme=rules）：判定轮全部本地合成，不调模型——
    # VLM 三件套对本模式豁免（下一条必填门只挡 Link / wallbrain_choice）。
    rules_mode = str(args.watcher_scheme or "").strip().lower() == "rules"
    # 出厂不内置 watcher 判定端点（旧硬编码网关 / kimi-k3 已移除）：Link /
    # wallbrain_choice 必须显式提供 VLM 地址与模型（flag > VLM_WATCHER_* >
    # CEREBELLUM_VLM_*；Wall-Brain 的私网地址不是所有用户的默认值）。
    if not rules_mode and (
            not str(args.vlm_base_url or "").strip()
            or not str(args.vlm_model or "").strip()):
        ap.error("--vlm-base-url 与 --vlm-model 是必需的：出厂不再内置 watcher VLM 默认"
                 "（旧网关 / kimi-k3 已移除）；请显式传参或配置 VLM_WATCHER_BASE_URL +"
                 " VLM_WATCHER_MODEL（规则判定 watcher_scheme=rules 除外——它不调模型）")

    # 规则模式的默认节奏：纯本地读数判定，无模型往返——未显式给间隔/Hz 环境
    # 链时按 RULES_JUDGE_INTERVAL_S（0.2s 内部采样）发车；显式继承链照常生效。
    if rules_mode:
        try:
            _rules_iv = float(args.judge_interval_s or 0.0)
        except (TypeError, ValueError):
            _rules_iv = 0.0
        if _rules_iv <= 0 and not os.environ.get("VLM_WATCHER_JUDGE_HZ"):
            args.judge_interval_s = RULES_JUDGE_INTERVAL_S

    if not args.task_id:
        args.task_id = uuid.uuid4().hex

    requested_concurrency = args.judge_concurrency
    args.judge_concurrency = _judge_concurrency(requested_concurrency)
    if args.judge_concurrency != requested_concurrency:
        core.log({"phase": "judge_concurrency_clamped", "requested": requested_concurrency,
             "effective": args.judge_concurrency, "max": MAX_JUDGE_CONCURRENCY})

    Watcher(args, load_task(args.link_prompt_profile)).run()


if __name__ == "__main__":
    main()
