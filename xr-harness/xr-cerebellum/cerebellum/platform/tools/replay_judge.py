#!/usr/bin/env python3
"""离线判定重放 Harness：对已落盘 run 的 judge_frames，用「当前」判据
（Link 内置那套，watcher/link_task.py；--spec 可指向一份旧判据 JSON 做新旧对照）
重新走一遍与生产 _judge_one
完全同构的判定调用（同样的图片标签、同样的占位符替换、同样的四态归一化），
调用部署者指定的模型端点。用途：判据改动后，拿历史事故现场的画面验证新判据行为。

用法示例：

  python3 replay_judge.py --base-url https://vlm.example.com/v1 --run <dir> \
      --seq 12 --seq 13
  python3 replay_judge.py --base-url https://vlm.example.com/v1 --run <dir> --seq 5..9 --step 3 \
      --instruction "把所有马克笔放到棕色盒子里" \
      --spec /tmp/link_prompt_old.json      # 与旧判据对照（{"judge_prompt_lines": [...]}）
  python3 replay_judge.py --base-url https://vlm.example.com/v1 --run <dir> --seq 7 --no-initial --no-memory

依赖：judge_frames/（生产 run 需开启 judge_frames 才落盘）、watcher.log（诊断该
seq 时的活动子步 / snap_ts / 记忆重放）、run.json（指令清单）。全部缺失项可
用命令行覆盖。帧标签上的时钟用 watcher.log 里该 seq 的 snap_ts 复原。
"""
import argparse
import base64
import json
import string
import sys
import time
from pathlib import Path

PLATFORM_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLATFORM_DIR))

import watcher as W  # noqa: E402  (复用 _labeled_img/_direct_memory_evidence/归一化)
from memory_lane import k3_call  # noqa: E402


def _load_events(run_dir):
    events = []
    with open(Path(run_dir) / "watcher.log", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


def _memory_at(events, seq):
    """重放到 dispatch 该 seq 判定为止的记忆状态：长期记忆 = 该事件前最近一次
    long_summary；中期 = 那次压缩之后（或全程）最后 3 段 mid_summary，过
    _direct_memory_evidence 投影（与生产 judge 输入一致）。"""
    last_long, mids = "", []
    for event in events:
        if event.get("phase") == "watcher_judge" and event.get("seq") == seq:
            break
        if event.get("phase") == "long_summary":
            last_long = event.get("summary", "") or last_long
            mids = []  # 压缩即清空未合并的中期段（与 MemoryLane 一致）
        elif event.get("phase") == "mid_summary":
            mids.append(event.get("summary", ""))
    long_term = W._direct_memory_evidence(last_long)
    block = "\n".join(
        f"[段{i+1}] {W._direct_memory_evidence(m)}" for i, m in enumerate(mids[-3:]))
    return long_term, block or "(尚无中期记忆——任务刚开始。)"


def _seq_parse(spec):
    seqs = []
    for token in spec:
        if ".." in token:
            lo, hi = token.split("..", 1)
            seqs.extend(range(int(lo), int(hi) + 1))
        else:
            seqs.append(int(token))
    return seqs


def _clock(ts):
    try:
        value = float(ts)
        millis = int(round((value - int(value)) * 1000))
        if millis >= 1000:
            value += 1.0
            millis = 0
        return time.strftime("%H:%M:%S", time.localtime(value)) + f".{millis:03d}"
    except (TypeError, ValueError, OverflowError):
        return "time unavailable"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run", required=True, help="run 目录（含 judge_frames/、watcher.log）")
    ap.add_argument("--seq", required=True, nargs="+",
                    help="判定序号，如 12 或 3..9，可多个")
    ap.add_argument("--step", type=int, default=None,
                    help="子步号（1 起）；缺省取 watcher.log 中该 seq 记录的 step")
    ap.add_argument("--instruction", default=None,
                    help="覆盖子步指令文本（缺省取 run.json instructions[step-1]）")
    ap.add_argument("--no-initial", action="store_true", help="不带初始帧")
    ap.add_argument("--no-prev", action="store_true", help="不带上一判定帧")
    ap.add_argument("--no-memory", action="store_true", help="不带中/长期记忆")
    ap.add_argument("--spec", default="",
                    help="旧判据 JSON（{judge_prompt_lines|judge_prompt, ...}）做新旧对照；"
                         "缺省 = 用 Link 内置判据 watcher/link_task.py")
    ap.add_argument("--base-url", required=True, help="部署者指定的模型 API 地址")
    ap.add_argument("--model", default="kimi-k3")
    ap.add_argument("--raw-json", action="store_true", help="同时打印模型原始输出")
    args = ap.parse_args()

    run_dir = Path(args.run)
    # 判据来源：--spec 给旧对照文件，否则用 Link 内置那一套（预设层已取消）。
    if args.spec:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        lines = spec.get("judge_prompt_lines")
        prompt_template = "\n".join(lines) if lines else spec["judge_prompt"]
        budget = int(spec.get("thinking_budget", 2048))
        thinking = bool(spec.get("judge_thinking", False))
    else:
        spec = {}
        prompt_template = W.LINK_JUDGE_PROMPT
        budget, thinking = 2048, False
    run_meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    events = _load_events(run_dir)
    by_seq = {e.get("seq"): e for e in events if e.get("phase") == "watcher_judge"}
    frames_dir = run_dir / "judge_frames"

    for seq in _seq_parse(args.seq):
        logged = by_seq.get(seq, {})
        step = args.step or logged.get("step") or 1
        instructions = run_meta.get("instructions") or [run_meta.get("instruction", "")]
        instruction = (args.instruction or
                       (instructions[step - 1] if 0 < step <= len(instructions)
                        else instructions[0]))
        snap_ts = logged.get("snap_ts")
        long_term, mid_block = _memory_at(events, seq)
        if args.no_memory:
            long_term = "(no structured direct events)"
            mid_block = "(尚无中期记忆——任务刚开始。)"

        def _frame(name):
            path = frames_dir / name
            return base64.b64encode(path.read_bytes()).decode() if path.is_file() else None

        current = {cam: _frame(f"seq{seq:04d}_{cam}.jpg") for cam in ("front", "left", "right")}
        if not all(current.values()):
            print(f"seq {seq}: 缺帧，跳过（{[k for k, v in current.items() if not v]}）", file=sys.stderr)
            continue
        # PREVIOUS（2026-09-19 起进入生产判定的琥珀上一判定帧）：重放对齐——
        # dump 里 seq-1 的前摄即生产当次的 prev 锁存（同一 _dispatch_loop 节奏）。
        prev_b64 = None
        if not args.no_prev:
            prev_b64 = _frame(f"seq{seq - 1:04d}_front.jpg")
        prev_ts = (by_seq.get(seq - 1) or {}).get("snap_ts")
        initial_b64 = None
        if not args.no_initial:
            initial_b64 = (_frame(f"initial_front_step{step}.jpg")
                           or _frame("initial_front.jpg"))
        init_ts = run_meta.get("started_at")

        image_layout = (
            "IMAGE ROLES AND CAPTURE TIMES ARE PRINTED DIRECTLY ON EACH IMAGE. "
            "The first 3 green tags mark simultaneous CURRENT FRONT, CURRENT LEFT "
            "WRIST and CURRENT RIGHT WRIST views."
            + (" The next amber tag marks the PREVIOUS front view from one judge "
               "period earlier: compare it with CURRENT to read the direction of "
               "motion and whether the scene has settled." if prev_b64 else "")
            + (" The final red tag marks the INITIAL/HISTORY reference only; it "
               "never shows the present." if initial_b64 else ""))
        step_total = (f"This is sub-step {step} of {len(instructions)} in the plan; "
                      "only THIS sub-step's goal matters."
                      if len(instructions) > 1 else "")
        prompt_text = string.Template(prompt_template).safe_substitute(
            instruction=instruction, long_term=long_term, mid_term_block=mid_block,
            history_block="", task=instruction, vla_status="", correction_status="",
            image_layout=image_layout, step_total=step_total, robot_state="",
            elapsed="0.0", seq=seq)
        try:
            relative_s = max(0.0, float(snap_ts) - float(init_ts))
        except (TypeError, ValueError):
            relative_s = 0.0
        time_label = f"T+{relative_s:.1f}s | {_clock(snap_ts)}"
        content = []
        for label, cam in (("CURRENT / FRONT / NOW", "front"),
                           ("CURRENT / LEFT WRIST / NOW", "left"),
                           ("CURRENT / RIGHT WRIST / NOW", "right")):
            content.append(W._labeled_img(current[cam], label, current=True,
                                          time_label=time_label))
        if prev_b64:
            try:
                prev_gap = max(0.0, float(snap_ts) - float(prev_ts)) if prev_ts else 1.0
                p_label = f"T-{prev_gap:.1f}s | {_clock(prev_ts)}"
            except (TypeError, ValueError):
                p_label = "T-1.0s"
            content.append(W._labeled_img(prev_b64, "PREVIOUS / FRONT / ONE JUDGE PERIOD AGO",
                                          current=False, time_label=p_label,
                                          tone="previous"))
        # 生产顺序：current 3 路（绿）→ prev（琥珀）→ initial（红）→ text。
        if initial_b64:
            content.append(W._labeled_img(initial_b64, "INITIAL / FRONT / HISTORY ONLY",
                                          current=False, time_label=f"T+0.0s | {_clock(init_ts)}"))
        content.append({"type": "text", "text": prompt_text})

        text, infer_s, finish = k3_call(
            args.base_url, args.model, "", content,
            budget=budget, thinking=thinking)
        v = W.parse_json(text)
        state = str(v.get("state", "ongoing")).strip().lower()
        if state == "incomplete" or state not in W.JUDGE_STATES:
            state = "ongoing"
        action_match = v.get("action_match")
        if action_match not in (True, False):
            action_match = None
        if action_match is False and state in ("ongoing", "complete"):
            state = "mistake"
        print(json.dumps({
            "seq": seq, "step": step, "state": state, "action_match": action_match,
            "reason": str(v.get("reason", ""))[:160], "infer_s": infer_s,
            "named_objects_located": v.get("named_objects_located"),
            "finish": finish, "held": v.get("current_held_object"),
            "was": {"state": logged.get("state"), "reason": (logged.get("reason") or "")[:80]},
        }, ensure_ascii=False))
        if args.raw_json:
            print("  raw:", text)


if __name__ == "__main__":
    main()
