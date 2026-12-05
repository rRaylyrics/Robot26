#!/usr/bin/env python3
"""teleop_ab.py —— 接管遥操「跟手度」A/B 对比（改造方案阶段 1）。

输入：两份 teleop_diag 录制文件（motion/teleop_diag.py 产出）——一次厂商原生
遥操模式的录制、一次我们接管/纯遥操的录制，**同一操作员、同一动作脚本**。

输出：逐项指标对照表 + PASS/FAIL 判定（阈值来自改造方案 §1）+ 可选 JSON。

用法：
    python3 teleop_ab.py vendor.jsonl ours.jsonl
    python3 teleop_ab.py vendor.jsonl ours.jsonl --label-a 厂商 --label-b 我们
    python3 teleop_ab.py ours.jsonl                 # 单份分析
    python3 teleop_ab.py a.jsonl b.jsonl --json report.json

指标口径（与 teleop_diag 的离线对账口径一致）：
    cmd_age_p95   scmd 每拍相对「主臂最新一拍的 wall 时刻」的年龄（ms）——输入→输出滞后
    hdr_age_p95   同上，但用 header 戳（厂商每跳重写戳，仅作参考）
    track_*       从臂实际位姿 vs 主臂位姿（跟手误差）：位置 m / 姿态 deg
    exec_*        从臂实际位姿 vs 从臂指令（执行误差）：位置 m / 姿态 deg
    in/out_hz     主臂输入频率 / 从臂指令频率
    dup_ratio     从臂指令中「与上一拍完全相同」的比例（看门狗双发的直接证据）
    gap_max_ms    从臂指令最大间隔（ms）
    grip_lat_ms   扳机首次明显动作 → 夹爪指令首次变化（软离合接通延迟）
"""

import argparse
import bisect
import json
import math
import sys

POSE_MASTER = ("mpose_L", "mpose_R")
POSE_CMD = ("scmd_L", "scmd_R")
POSE_ACT = ("spose_L", "spose_R")
TRIGGER = ("mtrig_L", "mtrig_R")
GCMD = ("sgcmd_L", "sgcmd_R")
GFB = ("sgripfb_L", "sgripfb_R")

PAIR_TOL_MS = 20.0
GRIPPER_SPAN = 1.53          # 厂商 G 夹爪量程（standby_mixin._GRIPPER_MAX_POSITION）
GRIPPER_STEP_FRAC = 0.05     # 扳机"明显动作"判据：量程的 5%
GRIPPER_CMD_TOL = 1e-3       # 夹爪指令"变了"判据


# ── 基础统计 ────────────────────────────────────────────────────────────────

def pct(values, p):
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = int(math.ceil(p * len(ordered))) - 1
    rank = max(0, min(len(ordered) - 1, rank))
    return float(ordered[rank])


def quat_angle_deg(a, b):
    if len(a) < 7 or len(b) < 7:
        return None
    dot = a[3] * b[3] + a[4] * b[4] + a[5] * b[5] + a[6] * b[6]
    dot = min(1.0, abs(dot))
    return math.degrees(2.0 * math.acos(dot))


def pos_dist(a, b):
    if len(a) < 3 or len(b) < 3:
        return None
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


# ── 读取 diag ──────────────────────────────────────────────────────────────

class Diag:
    def __init__(self, path):
        self.path = path
        self.meta = {}
        self.summary = {}
        self.data = {}
        self.bad_lines = 0
        self._load()

    def _load(self):
        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    self.bad_lines += 1
                    continue
                kind = rec.get("type")
                if kind == "meta":
                    self.meta = rec
                    continue
                if kind == "summary":
                    self.summary = rec
                    continue
                ch = rec.get("c")
                if not ch:
                    continue
                try:
                    t = int(rec.get("t") or 0)
                    h = int(rec.get("h") or 0)
                except (TypeError, ValueError):
                    continue
                self.data.setdefault(ch, []).append((t, h, rec))

    def series(self, ch):
        """-> (times, vectors)：只保留带 v 的样本，时间与向量一一对齐。"""
        ts, vs = [], []
        for t, _h, rec in self.data.get(ch, []):
            v = rec.get("v")
            if not isinstance(v, list) or not v:
                continue
            try:
                vs.append([float(x) for x in v])
                ts.append(t)
            except (TypeError, ValueError):
                continue
        return ts, vs

    def times(self, ch):
        return [t for t, _h, _r in self.data.get(ch, [])]

    def labels(self):
        return int(self.meta.get("started_unix_ms") or 0)


# ── 指标原语 ────────────────────────────────────────────────────────────────

def cmd_age_ms(src_t, dst_t):
    if not src_t or not dst_t:
        return []
    out = []
    for t in dst_t:
        i = bisect.bisect_right(src_t, t) - 1
        if i < 0:
            continue
        out.append(float(t - src_t[i]))
    return out


def pair_nearest(a_t, b_t, tol_ms):
    if not a_t or not b_t:
        return []
    pairs = []
    for i, t in enumerate(a_t):
        j = bisect.bisect_left(b_t, t)
        best = None
        for cand in (j - 1, j):
            if 0 <= cand < len(b_t):
                d = abs(b_t[cand] - t)
                if best is None or d < best[0]:
                    best = (d, cand)
        if best is None or best[0] > tol_ms:
            continue
        pairs.append((i, best[1]))
    return pairs


def error_pair(a_t, a_v, b_t, b_v, tol_ms):
    """a 为被评估侧（从臂实际），b 为参照侧（主臂 / 指令）。"""
    pos, rot = [], []
    for i, j in pair_nearest(a_t, b_t, tol_ms):
        d = pos_dist(a_v[i], b_v[j])
        if d is not None:
            pos.append(d)
        ang = quat_angle_deg(a_v[i], b_v[j])
        if ang is not None:
            rot.append(ang)
    return pos, rot


def speeds(ts, vs):
    out = []
    for i in range(1, len(ts)):
        dt = (ts[i] - ts[i - 1]) / 1000.0
        if dt <= 1e-6:
            continue
        d = pos_dist(vs[i], vs[i - 1])
        if d is None:
            continue
        out.append(d / dt)
    return out


def gaps_ms(ts):
    if len(ts) < 2:
        return []
    return [float(ts[i] - ts[i - 1]) for i in range(1, len(ts))]


def duplicate_ratio(ts, vs, tol=1e-9):
    total = 0
    dup = 0
    for i in range(1, len(ts)):
        if ts[i] - ts[i - 1] <= 0:
            continue
        total += 1
        n = min(len(vs[i]), len(vs[i - 1]))
        same = True
        for k in range(n):
            if abs(vs[i][k] - vs[i - 1][k]) > tol:
                same = False
                break
        if same:
            dup += 1
    return (dup / total) if total else 0.0


def gripper_latency(trig_t, trig_v, cmd_t, cmd_v):
    if not trig_t or not trig_v or not cmd_t or len(cmd_v) < 2:
        return None
    base = trig_v[0][0]
    trigger_at = None
    for i in range(1, len(trig_t)):
        if abs(trig_v[i][0] - base) >= GRIPPER_SPAN * GRIPPER_STEP_FRAC:
            trigger_at = trig_t[i]
            break
    if trigger_at is None:
        return None
    j0 = max(0, bisect.bisect_left(cmd_t, trigger_at) - 1)
    prev = j0
    for j in range(j0 + 1, len(cmd_t)):
        if abs(cmd_v[j][0] - cmd_v[prev][0]) > GRIPPER_CMD_TOL:
            return float(cmd_t[j] - trigger_at)
        prev = j
    return None


def safe(label, fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 —— 单指标失败不拖垮整份报告
        print("[teleop_ab] 指标 {} 计算失败: {}: {}".format(
            label, type(exc).__name__, exc), file=sys.stderr)
        return None


# ── 单份分析 ────────────────────────────────────────────────────────────────

def analyse(path):
    d = Diag(path)
    m = {"path": path, "meta": d.meta, "bad_lines": d.bad_lines}

    mp_t, mp_v = d.series("mpose_L")
    if not mp_t:
        mp_t, mp_v = d.series("mpose_R")
    sc_t, sc_v = d.series("scmd_L")
    if not sc_t:
        sc_t, sc_v = d.series("scmd_R")
    sp_t, sp_v = d.series("spose_L")
    if not sp_t:
        sp_t, sp_v = d.series("spose_R")

    duration_ms = None
    if d.meta.get("started_unix_ms") and d.summary.get("stopped_unix_ms"):
        try:
            duration_ms = int(d.summary["stopped_unix_ms"]) - int(
                d.meta["started_unix_ms"])
        except (TypeError, ValueError):
            duration_ms = None
    if not duration_ms:
        all_t = [t for t, _h, _r in d.data.get("mpose_L", [])] or \
                [t for t, _h, _r in d.data.get("scmd_L", [])]
        duration_ms = (max(all_t) - min(all_t)) if len(all_t) > 1 else 0
    m["duration_ms"] = duration_ms

    def hz(ts):
        if not ts or duration_ms <= 0:
            return None
        return len(ts) * 1000.0 / float(duration_ms)

    m["in_hz"] = hz(mp_t)
    m["out_hz"] = hz(sc_t)
    m["act_hz"] = hz(sp_t)
    m["in_samples"] = len(mp_t)
    m["out_samples"] = len(sc_t)
    m["act_samples"] = len(sp_t)
    m["trigger_samples"] = len(d.times("mtrig_L")) or len(d.times("mtrig_R"))
    m["gcmd_samples"] = len(d.times("sgcmd_L")) or len(d.times("sgcmd_R"))
    m["out_in_ratio"] = (m["out_hz"] / m["in_hz"]) if (m["in_hz"] and m["out_hz"]) else None

    ages = safe("cmd_age", lambda: cmd_age_ms(mp_t, sc_t))
    m["cmd_age_p50"] = pct(ages or [], 0.5)
    m["cmd_age_p95"] = pct(ages or [], 0.95)
    m["cmd_age_max"] = max(ages) if ages else None
    m["cmd_age_n"] = len(ages or [])

    mp_h = [h for _t, h, _r in d.data.get("mpose_L", []) if h]
    sc_h = [h for _t, h, _r in d.data.get("scmd_L", []) if h]
    hages = safe("hdr_age", lambda: cmd_age_ms(mp_h, sc_h))
    m["hdr_age_p50"] = pct(hages or [], 0.5)
    m["hdr_age_p95"] = pct(hages or [], 0.95)

    tpos, trot = safe("track", lambda: error_pair(sp_t, sp_v, mp_t, mp_v,
                                                  PAIR_TOL_MS)) or ([], [])
    m["track_pos_p50"] = pct(tpos, 0.5)
    m["track_pos_p95"] = pct(tpos, 0.95)
    m["track_rot_p50"] = pct(trot, 0.5)
    m["track_rot_p95"] = pct(trot, 0.95)

    epos, erot = safe("exec", lambda: error_pair(sp_t, sp_v, sc_t, sc_v,
                                                 PAIR_TOL_MS)) or ([], [])
    m["exec_pos_p50"] = pct(epos, 0.5)
    m["exec_pos_p95"] = pct(epos, 0.95)
    m["exec_rot_p95"] = pct(erot, 0.95)

    m["in_speed_p95"] = pct(safe("in_speed", lambda: speeds(mp_t, mp_v)) or [], 0.95)
    m["out_speed_p95"] = pct(safe("out_speed", lambda: speeds(sc_t, sc_v)) or [], 0.95)
    m["act_speed_p95"] = pct(safe("act_speed", lambda: speeds(sp_t, sp_v)) or [], 0.95)

    g = safe("gaps", lambda: gaps_ms(sc_t))
    m["gap_p50"] = pct(g or [], 0.5)
    m["gap_max"] = max(g) if g else None
    m["dup_ratio"] = safe("dup", lambda: duplicate_ratio(sc_t, sc_v))

    tg_t, tg_v = d.series("mtrig_L")
    if not tg_t:
        tg_t, tg_v = d.series("mtrig_R")
    gc_t, gc_v = d.series("sgcmd_L")
    if not gc_t:
        gc_t, gc_v = d.series("sgcmd_R")
    m["grip_lat_ms"] = safe("grip_lat", lambda: gripper_latency(tg_t, tg_v, gc_t, gc_v))
    m["gcmd_changes"] = safe("gcmd_changes", lambda: len(set(
        round(v[0], 4) for v in gc_v))) if gc_v else 0
    return m


# ── 报告 ────────────────────────────────────────────────────────────────────

def fmt(value, digits=2, unit=""):
    if value is None:
        return "N/A"
    if isinstance(value, float):
        return "{:.{d}f}{u}".format(value, d=digits, u=unit)
    return "{}{}".format(value, unit)


def scaled(value, scale):
    """把原始值换算到展示单位（int/float 都换算；bool/None 原样）。"""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value * scale
    return value


ROWS = [
    ("时长 (s)", "duration_ms", 0.001, 1, "s"),
    ("主臂输入 (Hz)", "in_hz", 1, 1, "Hz"),
    ("从臂指令 (Hz)", "out_hz", 1, 1, "Hz"),
    ("输入→输出比", "out_in_ratio", 1.0, 3, ""),
    ("指令年龄 p50 (ms)", "cmd_age_p50", 1, 2, "ms"),
    ("指令年龄 p95 (ms)", "cmd_age_p95", 1, 2, "ms"),
    ("指令年龄 max (ms)", "cmd_age_max", 1, 2, "ms"),
    ("header 年龄 p95 (ms)", "hdr_age_p95", 1, 2, "ms"),
    ("跟手位置误差 p50 (m)", "track_pos_p50", 1, 4, "m"),
    ("跟手位置误差 p95 (m)", "track_pos_p95", 1, 4, "m"),
    ("跟手姿态误差 p50 (deg)", "track_rot_p50", 1, 2, "deg"),
    ("跟手姿态误差 p95 (deg)", "track_rot_p95", 1, 2, "deg"),
    ("执行误差 p95 (m)", "exec_pos_p95", 1, 4, "m"),
    ("主臂速度 p95 (m/s)", "in_speed_p95", 1, 3, "m/s"),
    ("从臂指令速度 p95 (m/s)", "out_speed_p95", 1, 3, "m/s"),
    ("从臂实际速度 p95 (m/s)", "act_speed_p95", 1, 3, "m/s"),
    ("指令间隔 p50 (ms)", "gap_p50", 1, 2, "ms"),
    ("指令间隔 max (ms)", "gap_max", 1, 2, "ms"),
    ("指令重复帧比例", "dup_ratio", 1.0, 4, ""),
    ("夹爪接通延迟 (ms)", "grip_lat_ms", 1, 1, "ms"),
]


def verdicts(a, b):
    """按改造方案 §1 的阈值给判定。a=厂商基线，b=我们。"""
    out = []
    lag_a, lag_b = a.get("cmd_age_p95"), b.get("cmd_age_p95")
    if lag_a is not None and lag_b is not None:
        out.append(("指令年龄 p95 ≤ 厂商 + 5ms", lag_b <= lag_a + 5.0,
                    "{} vs {} + 5".format(fmt(lag_b), fmt(lag_a))))
    pa, pb = a.get("track_pos_p95"), b.get("track_pos_p95")
    if pa is not None and pb is not None:
        limit = pa * 1.1 if pa > 1e-6 else None
        ok = (pb <= limit) if limit is not None else (pb <= 1e-4)
        out.append(("跟手位置误差 p95 ≤ 厂商 ×1.1", ok,
                    "{} vs {}".format(fmt(pb, 4), fmt(limit, 4))))
    ra, rb = a.get("track_rot_p95"), b.get("track_rot_p95")
    if ra is not None and rb is not None:
        out.append(("跟手姿态误差 p95 ≤ 厂商 ×1.1", rb <= ra * 1.1,
                    "{} vs {}".format(fmt(rb), fmt(ra * 1.1))))
    ia, ib = a.get("in_hz"), b.get("in_hz")
    oa, ob = a.get("out_hz"), b.get("out_hz")
    if ia and ib and oa and ob:
        out.append(("指令发布速率 ≥ 主臂输入速率 (×0.98)",
                    ob >= ib * 0.98, "{} vs {}".format(fmt(ob, 1), fmt(ib * 0.98, 1))))
    da, db = a.get("dup_ratio"), b.get("dup_ratio")
    if da is not None and db is not None:
        out.append(("重复帧比例不高于厂商 + 0.05", db <= da + 0.05,
                    "{} vs {}".format(fmt(db, 4), fmt(da + 0.05, 4))))
    ga, gb = a.get("gap_max"), b.get("gap_max")
    if ga is not None and gb is not None:
        out.append(("最大指令间隔 ≤ 厂商 + 20ms", gb <= ga + 20.0,
                    "{} vs {}".format(fmt(gb), fmt(ga + 20.0))))
    la, lb = a.get("grip_lat_ms"), b.get("grip_lat_ms")
    if la is not None and lb is not None:
        out.append(("夹爪接通延迟 ≤ 厂商 + 30ms", lb <= la + 30.0,
                    "{} vs {}".format(fmt(lb, 1), fmt(la + 30.0))))
    return out


def print_report(a, b, label_a, label_b):
    print("=" * 78)
    print("接管遥操 A/B 跟手度对比")
    print("  A(基线) = {}  {}".format(label_a, a.get("path")))
    print("  B(待评) = {}  {}".format(label_b, b.get("path")))
    if b.get("bad_lines"):
        print("  [warn] B 有 {} 行无法解析".format(b["bad_lines"]))
    print("=" * 78)
    print("{:<28}{:>16}{:>16}{:>14}".format("指标", "A(基线)", "B(待评)", "B/A"))
    print("-" * 78)
    for title, key, scale, digits, unit in ROWS:
        va, vb = a.get(key), b.get(key)
        sa = fmt(scaled(va, scale), digits, unit)
        sb = fmt(scaled(vb, scale), digits, unit)
        if isinstance(va, float) and isinstance(vb, float) and abs(va) > 1e-9:
            ratio = "{:.2f}x".format(vb / va)
        else:
            ratio = "-"
        print("{:<28}{:>16}{:>16}{:>14}".format(title, sa, sb, ratio))
    print("-" * 78)
    results = verdicts(a, b)
    if results:
        print("判定（阈值 = 改造方案 §1）：")
        all_ok = True
        for name, ok, detail in results:
            all_ok = all_ok and ok
            print("  [{}] {:<40} {}".format("PASS" if ok else "FAIL", name, detail))
        print("  => 总体：{}".format("PASS" if all_ok else "FAIL"))
    else:
        print("判定：数据不足（缺少主臂/从臂指令通道）")
    print("=" * 78)
    return results


def print_single(m, label):
    print("=" * 78)
    print("接管遥操单份分析：{}  {}".format(label, m.get("path")))
    print("=" * 78)
    for title, key, scale, digits, unit in ROWS:
        v = m.get(key)
        print("{:<28}{:>16}".format(
            title, fmt(scaled(v, scale), digits, unit)))
    print("=" * 78)


def main(argv=None):
    ap = argparse.ArgumentParser(description="接管遥操 A/B 跟手度对比")
    ap.add_argument("files", nargs="+", help="teleop-diag JSONL（1 或 2 份）")
    ap.add_argument("--label-a", default="A")
    ap.add_argument("--label-b", default="B")
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    if len(args.files) == 1:
        m = analyse(args.files[0])
        print_single(m, args.label_a)
        payload = {"mode": "single", "a": m}
    elif len(args.files) == 2:
        a = analyse(args.files[0])
        b = analyse(args.files[1])
        results = print_report(a, b, args.label_a, args.label_b)
        payload = {
            "mode": "ab",
            "a": a,
            "b": b,
            "verdicts": [{"name": n, "pass": bool(ok), "detail": d}
                         for n, ok, d in results],
        }
    else:
        ap.error("只支持 1 份（单份分析）或 2 份（A/B 对比）")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        print("[teleop_ab] JSON 报告 -> {}".format(args.json))
    return 0


if __name__ == "__main__":
    sys.exit(main())
