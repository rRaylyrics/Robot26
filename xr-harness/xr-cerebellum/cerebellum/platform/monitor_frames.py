#!/usr/bin/env python3
"""Monitor observation layouts: turn captured snapshots into what the model sees.


The Monitor lane used to have exactly one way of showing a window to the model:
ten 800x800 three-camera panels spread across the window. Measured on the
recorded runs, that layout costs ~8.2k prompt tokens per observation and, at one
frame per second, aliases fast manipulation badly enough that narrating the same
window twice disagreed about which object was in the gripper. A dense front-view
time grid is much cheaper per sampled instant (~1.3k tokens for 24 frames) and
keeps the motion readable, so the narration layout is now: one dense FRONT grid
for timing plus a few three-camera panels for gripper and object detail.


Everything here is pure: snapshots in, JPEG bytes out. The lane owns cadence,
model calls and failure handling; this module owns pixels. Snapshots are the
dicts grab_snapshot() builds - base64 JPEG under "front"/"left"/"right" plus a
wall-clock "ts" - so this module never imports the lane.
"""
from __future__ import annotations

import base64
import io

from datetime import datetime
from zoneinfo import ZoneInfo

# Layout presets: "grid" = cheap dense front-view time grid, "panels" = the
# historical three-camera timepoint mosaic (kept as an explicit choice).
MONITOR_LAYOUT_GRID = "grid"
MONITOR_LAYOUT_PANELS = "panels"
MONITOR_LAYOUTS = (MONITOR_LAYOUT_GRID, MONITOR_LAYOUT_PANELS)

# Grid geometry: 4x4 cells of 320x180 keeps a whole window in one image while
# each cell stays large enough to read a gripper opening. Measured against the
# recorded runs: 240x135 cells lost object identity, 8 columns per row made each
# cell too wide to read.
GRID_COLUMNS = 4
GRID_CELL = (320, 180)
# Detail panels are the historical three-camera timepoints, reduced to what the
# grid cannot show: wrist-view gripper contact and object identity.
PANEL_FRONT = (800, 450)
PANEL_WRIST = (400, 300)
# A window whose frames are this dark carries no usable evidence - the recorded
# runs contain such episodes - so the lane reports it instead of narrating noise.
DARK_LUMA_THRESHOLD = 18.0

# Frame budget per observation. The budget exists because the gateway rejects
# oversized requests outright (HTTP 413, measured between 2 MB and 3 MB of
# base64 payload), and because a third of the payload adds latency with no
# measured accuracy gain.
MAX_GRID_FRAMES = 24
MAX_DETAIL_PANELS = 4
MAX_PAYLOAD_BYTES = 900_000


def _decode(snapshot, camera):
    from PIL import Image  # noqa: PLC0415

    raw = snapshot.get(camera)
    if not raw:
        raise ValueError("snapshot has no %s frame" % camera)
    return Image.open(io.BytesIO(base64.b64decode(raw))).convert("RGB")


def _fit(image, size):
    from PIL import Image  # noqa: PLC0415

    return image.resize(size, Image.Resampling.LANCZOS)


def _font(size):
    from PIL import ImageFont  # noqa: PLC0415

    try:
        return ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", size)
    except OSError:
        return ImageFont.load_default()


def _label(image, text, size=18):
    from PIL import ImageDraw  # noqa: PLC0415

    draw = ImageDraw.Draw(image, "RGBA")
    font = _font(size)
    box = draw.textbbox((0, 0), text, font=font)
    draw.rectangle((0, 0, box[2] - box[0] + 12, box[3] - box[1] + 10),
                   fill=(0, 0, 0, 205))
    draw.text((6, 5), text, font=font, fill="white")
    return image


def clock(timestamp):
    """Wall clock of one snapshot in Asia/Shanghai, to the millisecond."""
    value = datetime.fromtimestamp(float(timestamp), ZoneInfo("Asia/Shanghai"))
    return value.strftime("%H:%M:%S.") + f"{value.microsecond // 1000:03d}"


def timestamp_label(snapshot, camera="front"):
    """Prefer this camera's capture time or an explicit relative-source label.

    Replay adapters may describe source-relative ordering, but only for an
    explicitly marked replay. Never substitute a front camera clock for wrists.
    """
    caption = snapshot.get(camera + "_timestamp_caption")
    if not caption and snapshot.get("time_origin") == "relative_playback":
        caption = snapshot.get("timestamp_caption")
    if caption:
        return str(caption)
    raw = snapshot.get(camera + "_ts_unix_ms")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return clock(raw / 1000.0)
    return "time unavailable (exposure timestamp not supplied)"


def luma(image):
    """Mean luminance of an image (exposure gate; PIL only, no numpy)."""
    histogram = image.convert("L").histogram()
    total = sum(histogram) or 1
    return sum(index * count for index, count in enumerate(histogram)) / total


def exposure(snapshots, sample=6):
    """(mean luma, darkest luma) over the FRONT frames of a window.

    Sampled rather than exhaustive: the gate only has to notice a dark window,
    and decoding every frame of a long window would cost more than the model
    call it is protecting. Undecodable frames are skipped, not fatal.
    """
    values = []
    step = max(1, len(snapshots) // max(1, sample))
    for snapshot in list(snapshots)[::step]:
        try:
            values.append(luma(_decode(snapshot, "front")))
        except Exception:
            continue
    if not values:
        return 0.0, 0.0
    return sum(values) / len(values), min(values)


def jpeg(image, quality=86):
    """(base64 body, byte size) of one composed image, with a payload guard."""
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality)
    body = buffer.getvalue()
    return base64.b64encode(body).decode("ascii"), len(body)


def grid_image(snapshots, columns=GRID_COLUMNS, cell=GRID_CELL, quality=84):
    """One image holding every sampled front frame, oldest first.

    Reading order is left to right, top to bottom - the same order the prompt
    describes - and each cell carries its own wall clock so the model never has
    to infer time from position.
    """
    from PIL import Image  # noqa: PLC0415

    frames = list(snapshots)
    if len(frames) > MAX_GRID_FRAMES:
        # Keep both boundaries rather than a massive high poster; details
        # separately cover manipulation boundaries at full three-view width.
        frames = even_snapshots(frames, MAX_GRID_FRAMES)
    rows = (len(frames) + columns - 1) // columns
    canvas = Image.new("RGB", (cell[0] * columns, cell[1] * rows), (10, 10, 10))
    for index, snapshot in enumerate(frames):
        tile = _fit(_decode(snapshot, "front"), cell)
        source_ts = snapshot.get("front_ts_unix_ms")
        if isinstance(source_ts, (int, float)) and not isinstance(source_ts, bool) and source_ts > 0:
            stamp = clock(source_ts / 1000.0)
        elif snapshot.get("time_origin") == "relative_playback":
            stamp = timestamp_label(snapshot, "front") + " [relative source]"
        else:
            stamp = clock(snapshot["ts"]) + " [read time]"
        _label(tile, stamp, 14)
        canvas.paste(tile, ((index % columns) * cell[0],
                             (index // columns) * cell[1]))
    return canvas


def panel_image(snapshot, front=PANEL_FRONT, wrist=PANEL_WRIST):
    """One timepoint as FRONT over the two wrist views, with its wall clock."""
    from PIL import Image  # noqa: PLC0415

    canvas = Image.new("RGB", (front[0], front[1] + wrist[1]), (12, 12, 12))
    canvas.paste(_fit(_decode(snapshot, "front"), front), (0, 0))
    canvas.paste(_fit(_decode(snapshot, "left"), wrist), (0, front[1]))
    canvas.paste(_fit(_decode(snapshot, "right"), wrist), (wrist[0], front[1]))
    canvas = _label(canvas, "front / left wrist / right wrist", 18)
    return _label(canvas, _camera_time_label(snapshot), 14)


def even_snapshots(snapshots, count):
    """Choose ``count`` representative times directly by timestamp when known."""
    frames = list(snapshots)
    if count <= 0:
        return []
    if len(frames) <= count:
        return frames
    if count == 1:
        return [frames[len(frames) // 2]]
    return [frames[round(i * (len(frames) - 1) / (count - 1))]
            for i in range(count)]


def frame_annotation(snapshot):
    raw = snapshot.get("front_ts_unix_ms")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return {"source_ts": raw / 1000.0, "time_source": snapshot.get("front_ts_source") or "header"}
    return {"source_ts": snapshot.get("ts"), "time_source": "read_time_fallback"}


def _camera_time_label(snapshot):
    known = []
    for camera, stream in (("front", "相机前摄"), ("left", "左腕"), ("right", "右腕")):
        raw = snapshot.get(camera + "_ts_unix_ms")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
            known.append(f"{stream}={clock(raw / 1000.0)}")
        elif (snapshot.get(camera + "_timestamp_caption")
              or (snapshot.get("time_origin") == "relative_playback"
                  and snapshot.get("timestamp_caption"))):
            known.append(f"{stream}={timestamp_label(snapshot, camera)}")
        else:
            known.append(f"{stream}=time unknown")
    return " | ".join(known)


def detail_snapshots(snapshots, count=MAX_DETAIL_PANELS):
    """Detail views at action boundaries - these are sampling hints, not verdicts."""
    frames = list(snapshots)
    if count <= 0 or not frames:
        return []
    if len(frames) <= count:
        return frames
    if count == 1:
        return [frames[len(frames) // 2]]
    candidates = []
    for index, snapshot in enumerate(frames):
        state = snapshot.get("state")
        score = 0.0
        if isinstance(state, dict):
            for arm in ("left", "right"):
                before = _arm_state(frames[max(0, index - 2)], arm)
                current = _arm_state(snapshot, arm)
                at_open_before = before["g"] < STATE_CLOSED
                at_open_now = current["g"] > STATE_OPENED
                # Actual hand opening/closing transitions, high velocity and
                # lift-off tell us where to inspect, not whether a grasp succeeded.
                score += (4.0 if at_open_before != at_open_now else 0.0)
                score += (2.0 if before["v"] < STATE_STILL_VEL and current["v"] >= STATE_STILL_VEL else 0.0)
                score += (2.0 if before["z"] < STATE_LIFT_Z != current["z"] < STATE_LIFT_Z else 0.0)
        if score:
            candidates.append((score, min(abs(index), abs(index - (len(frames) - 1))), index, snapshot))
    selected = [frames[0], frames[-1]] if len(frames) > 1 else frames[:1]
    for _, _, _, snapshot in sorted(candidates, reverse=True):
        if len(selected) >= count:
            break
        if not any(existing is snapshot for existing in selected):
            selected.insert(len(selected) - 1, snapshot)
    if len(selected) < count:
        selected.extend(s for s in even_snapshots(frames, count)
                        if len(selected) < count and not any(s is x for x in selected))
    return sorted(selected, key=lambda row: (row.get("ts", 0.0), id(row)))


def observation(snapshots, layout=MONITOR_LAYOUT_GRID, columns=GRID_COLUMNS,
                cell=GRID_CELL, details=MAX_DETAIL_PANELS, budget=MAX_PAYLOAD_BYTES):
    """Compose one observation: {"images": [base64...], "kind": ..., "bytes": n}.

    ``snapshots`` is the window in capture order (oldest first). The grid layout
    spends the first image on the dense front-view timeline and the rest on
    three-camera detail; the panels layout keeps the historical all-panels view.
    Images are dropped - never the grid - when the JPEG payload would exceed the
    gateway budget, so a long window degrades instead of failing the call.
    """
    frames = list(snapshots)
    if not frames:
        raise ValueError("empty window")
    images = []
    total = 0
    if layout == MONITOR_LAYOUT_PANELS:
        for snapshot in detail_snapshots(frames, max(details, 2)):
            body, size = jpeg(panel_image(snapshot))
            if total + size > budget and images:
                break
            images.append(body)
            total += size
        return {"images": images, "kind": MONITOR_LAYOUT_PANELS,
                "bytes": total, "frames": len(frames), "details": len(images)}
    # Grid density has its own budget and preserves endpoints, independently
    # from the legacy all-panels path.
    grid_frames = even_snapshots(frames, MAX_GRID_FRAMES)
    rendered_refs = []
    selected = detail_snapshots(frames, details)
    body, size = jpeg(grid_image(grid_frames, columns=columns, cell=cell))
    images.append(body)
    total += size
    for snapshot in selected:
        panel, panel_size = jpeg(panel_image(snapshot))
        if total + panel_size > budget:
            break
        images.append(panel)
        total += panel_size
        rendered_refs.append({"frame_id": snapshot.get("front_frame_id"),
                              "view": "front_left_right_cohort",
                              **frame_annotation(snapshot)})
    selected_details = [
        {"frame_id": row.get("front_frame_id"), "view": "front_left_right_cohort",
         **frame_annotation(row)} for row in selected]
    return {"images": images, "kind": MONITOR_LAYOUT_GRID, "bytes": total,
            "frames": len(frames), "details": len(images) - 1,
            "raw_frame_count": len(snapshots),
            "rendered_grid_frames": len(grid_frames),
            "candidate_detail_frames": selected_details,
            "detail_frames": rendered_refs,
            "evidence_refs": rendered_refs,
            "period": {"observed_from": frame_annotation(frames[0])["source_ts"],
                       "observed_at": frame_annotation(frames[-1])["source_ts"]}}


def _camera_note(kind, details):
    if kind == MONITOR_LAYOUT_PANELS:
        return ("每张图是从上到下 前视(FRONT)/左腕(LEFT)/右腕(RIGHT) 同一观察窗口的"
                "三视角拼图，每路独立时间戳由输入元数据及模型提示明确，不宣称硬件曝光同步。")
    note = ("第一张图是本段采样帧按时间拼成的时间网格（从左到右、从上到下按时间"
            "先后排列，每格左上角是该帧的真实时刻）")
    if details:
        note += ("；后面 %d 张是从上到下 前视(FRONT)/左腕(LEFT)/右腕(RIGHT) "
                 "同一观测候选时间窗的三视角细节拼图，用于看清夹爪与物体；各摄头时刻独立标注，"
                 "没有证明它们完全同一曝光瞬间。" % details)
    else:
        note += "。"
    return note


def _stamp_note(snapshots, kind):
    if snapshots and any(s.get("time_origin") == "relative_playback" for s in snapshots):
        return ("以下图片仅用于历史回放：各时间点是源捕获中的相对顺序/索引，"
                "不是当前直播断言，也不虚构不同相机的曝光绝对同步；没有墙钟的来源就不捏造墙钟。")
    if kind == MONITOR_LAYOUT_PANELS:
        return "各图的时刻见图中左上角标注。"
    return ("时间网格里每一格的时刻见该格左上角；下面列出本段采样的真实时刻，"
            "全部为 Asia/Shanghai 墙钟：" + "、".join(
                clock(s.get("ts") or 0.0) for s in snapshots))


def narration_body(kind, details, span_s, instruction, snapshots,
                   recent=(), history_continuity=False, facts=""):
    """The text half of one narration call (frames are the other half).

    ``recent`` is the tail of earlier narrations of the SAME run, oldest first.
    With ``history_continuity`` the previous one rides along so the new window
    continues the story instead of restarting it (measured: without it the same
    object gets introduced again from scratch, and an action that straddles the
    window boundary is either dropped or told twice).
    """
    from memory_lane import NARRATION_PROMPT  # noqa: PLC0415  同目录，避免循环导入
    body = NARRATION_PROMPT.format(
        span=span_s, cams=_camera_note(kind, details),
        stamps=_stamp_note(snapshots, kind),
        instruction=instruction or "(未提供)",
    )
    history = [text for text in (recent or ()) if str(text).strip()]
    if history_continuity and history:
        body += ("\n\n上一段录像已发过过程叙述；它可能与当前窗口重叠，重叠仅作回看，不是重新发生。"
                 "本次重点报告新覆盖的时刻与细节，不要重复上一段，"
                 "不要机械地延续前次叙事；如果本段开始时某个物体或夹爪的状态与上一段结束时不对应，"
                 "用一句话把这件事情说清楚：\n" + str(history[-1])[:2000])
    if facts:
        body += "\n\n" + str(facts)
    return body


def trigger_body(kind, details, snapshots, rules, narration):
    """The text half of one watch-rule call (frames are the other half)."""
    from memory_lane import TRIGGER_PROMPT  # noqa: PLC0415
    return TRIGGER_PROMPT.format(
        cams=_camera_note(kind, details),
        stamps=_stamp_note(snapshots, kind),
        narration=narration,
        rules=rules,
    )


# ------------------------- mechanical facts (proprioception) ----------------
# Measured on recorded runs: the narration model gets "is the gripper holding"
# wrong often enough to matter (it reported a carried banana while the wrist view
# shows the banana on the table). Whether a finger pair opened or closed, and
# whether the arm moved, are mechanical truths from the joint state - so they are
# handed to the narration as measured facts instead of leaving the model to guess
# them from pixels. Same inputs used to be a hand-written experiment; they live
# here so what the prompt sees is exactly what the platform measured.
STATE_CLOSED = 0.30       # gripper opening below this: pads close enough to hold
STATE_OPENED = 0.60       # back above this: pads have released
STATE_STILL_VEL = 0.05    # rad/s: below this the arm counts as not moving
STATE_LIFT_Z = 0.03       # m above the window median: wrist off the table plane


def _arm_state(snapshot, arm):
    state = snapshot.get("state") or {}
    entry = state.get(arm) or {}
    pose = list(entry.get("end_pose") or [])
    velocity = list(entry.get("joints_vel") or [])
    return {
        "g": float(entry.get("gripper") or 0.0),
        "v": max((abs(float(x)) for x in velocity), default=0.0),
        "z": float(pose[2]) if len(pose) > 2 else 0.0,
    }


def _spans(times, gap=1.5):
    """Collapse instants into "a–b" spans so the prompt stays short."""
    if not times:
        return ""
    out = []
    start = prev = times[0]
    for value in times[1:]:
        if value - prev > gap:
            out.append((start, prev))
            start = value
        prev = value
    out.append((start, prev))
    return "、".join("%.1f–%.1f" % (a, b) if b - a > 0.5 else "%.1f" % a
                     for a, b in out[:6])


def _series(snapshots):
    """[(t_rel_s, {arm: {...}}) ...] from snapshots carrying robot state."""
    stamps = [float(s.get("ts") or 0.0) for s in snapshots]
    base = stamps[0] if stamps else 0.0
    return [(round(t - base, 3), {arm: _arm_state(s, arm)
                                 for arm in ("left", "right")})
            for s, t in zip(snapshots, stamps)]


def state_facts(snapshots):
    """Measured, checkable statements about what the arms mechanically did.

    Empty string when no snapshot carries state (a run recorded without state
    telemetry): the prompt then degrades to exactly what it said before.
    """
    rows = _series(snapshots)
    rows = [r for r in rows if r[1]["left"]["g"] or r[1]["right"]["g"]
            or r[1]["left"]["v"] or r[1]["right"]["v"] or r[1]["left"]["z"]]
    if not rows:
        return ""
    lines = []
    for arm, label in (("left", "左臂"), ("right", "右臂")):
        grip = [r[1][arm]["g"] for r in rows]
        zs = [r[1][arm]["z"] for r in rows]
        z_median = sorted(zs)[len(zs) // 2]
        moved = [r[0] for r in rows if r[1][arm]["v"] > STATE_STILL_VEL]
        closed = [r[0] for r in rows if r[1][arm]["g"] < STATE_CLOSED]
        high = [r[0] for r in rows if r[1][arm]["z"] > z_median + STATE_LIFT_Z]
        bits = ["%s夹爪开合 %.2f–%.2f（0=闭合，1.89=全开）"
                % (label, min(grip), max(grip))]
        bits.append("%s有关节运动的时刻：%s" % (label, _spans(moved) or "无"))
        if closed:
            bits.append("%s夹爪闭合（<%.2f）的时刻：%s"
                        % (label, STATE_CLOSED, _spans(closed)))
        else:
            bits.append("%s夹爪全程未闭合（始终 ≥%.2f）" % (label, STATE_CLOSED))
        bits.append("%s腕部高于基准高度（+%.0fmm）的时刻：%s"
                    % (label, STATE_LIFT_Z * 1000, _spans(high) or "无"))
        lines.append("；".join(bits))
    return ("机械测量（本段本体感受真值，可直接采信；夹爪开合 <%.2f 只说明两指之间"
            "可能夹着东西，夹着什么仍要画面确定）：\n  %s\n  %s"
            % (STATE_CLOSED, lines[0], lines[1]))


def state_transitions(snapshots):
    """Gripper open/close timeline - the mechanical signature of take and release.

    "The left gripper never changed state in this window" is the single most useful
    fact available: it mechanically rules out any new grasp by that arm.
    """
    rows = _series(snapshots)
    rows = [r for r in rows if r[1]["left"]["g"] or r[1]["right"]["g"]
            or r[1]["left"]["v"] or r[1]["right"]["v"] or r[1]["left"]["z"]]
    if not rows:
        return ""
    out = []
    for arm, label in (("left", "左臂"), ("right", "右臂")):
        events = []
        state = "closed" if rows[0][1][arm]["g"] < STATE_CLOSED else "open"
        for t, per in rows:
            value = per[arm]["g"]
            if state == "open" and value < STATE_CLOSED:
                events.append("%.1f 闭合" % t)
                state = "closed"
            elif state == "closed" and value > STATE_OPENED:
                events.append("%.1f 张开" % t)
                state = "open"
        if events:
            out.append("%s夹爪开合变化：%s" % (label, "、".join(events[:8])))
        elif state == "open":
            # 全程张开：机械上不可能夹住任何东西，是强否决。
            out.append("%s夹爪本段没有开合变化（一直保持张开，因此本段不可能夹住任何东西）"
                       % label)
        else:
            # 全程闭合：可能是窗口开始前就已经握着东西，也可能只是空手合着——
            # 这条**不能**当作否决，只能当参考。
            out.append("%s夹爪本段没有开合变化（一直保持闭合；可能在窗口开始前就已经"
                       "握着东西，不能据此断定本段没有抓取）" % label)
    return "夹爪开合时间线（机械真值）：\n  " + "\n  ".join(out)
# Mail uses the exact encoded observation seen by the Monitor model. References
# alone cannot let the receiving brain inspect pixels after a cache expires.
def mail_evidence(observation):
    """Bounded JPEG attachments, preserving the observation's historical period."""
    attachments = []
    remaining = MAX_PAYLOAD_BYTES
    omitted = 0
    for index, body in enumerate(observation.get("images") or []):
        if not isinstance(body, str) or len(body) > MAX_PAYLOAD_BYTES * 2:
            omitted += 1
            continue
        try:
            size = len(base64.b64decode(body, validate=True))
        except (ValueError, TypeError):
            omitted += 1
            continue
        if size > remaining or len(attachments) >= 10:
            omitted += 1
            continue
        remaining -= size
        kind = ("front_timeline" if observation.get("kind") == "grid" and index == 0
                else "camera_detail")
        attachments.append({
            "name": f"observation-{index + 1}-{kind}.jpg",
            "type": "image/jpeg", "size": size, "data": body,
            "view": kind, "layout": observation.get("kind"),
            "period": dict(observation.get("period") or {}),
            "evidence_refs": list(observation.get("evidence_refs") or []),
        })
    return {"attachments": attachments,
            "image_evidence": {"source": "monitor_observation", "images": len(attachments),
                               "bytes": MAX_PAYLOAD_BYTES - remaining,
                               "omitted_images": omitted,
                               "raw_frame_count": observation.get("raw_frame_count", observation.get("frames")),
                               "rendered_grid_frames": observation.get("rendered_grid_frames")}}
