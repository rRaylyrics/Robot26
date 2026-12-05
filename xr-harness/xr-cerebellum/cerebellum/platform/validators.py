#!/usr/bin/env python3
"""录制包数据质量校验（平台侧只读校验器）。

对照厂商 recorder 的 6 类 validator，为录制包目录补一层数据质量检查：

- camera_frame_count  <- bag_validation/camera_frame_count_validator（帧数短缺）
- camera_consistency  <- 同上的组内帧数比较（整路缺失 / 三路不一致）
- camera_duplicate_frames <- 自研（2026-09）：逐路重复帧比例——「左右腕看着
  不到 30fps」的可对账数字（三路帧数恒相等，短缺类校验器检不出内容重复）
- camera_sync_skew    <- 自研（2026-09）：三视角配对偏差 p50/p95/max——
  「三视角时间帧没对齐」的可对账数字（逐样本 |腕−前视| 头戳差）
- topic_semantic      <- bag_validation/topic_semantic_validator（消息存在性）
- static_frames       <- bag_recorder/static_detector（连续静止帧）
- sample_rate         <- bag_recorder/topic_freq_monitor（实测频率偏低）
- standard_bag        <- bag_validation/benchmark_data_validator 思路 + 标准 bag 产物

包内产物形状（只读；键名以 recordings.py 实际写入为准）：
- manifest.json：recordings._recording_finish 写；record_video / duration_s /
  task_id / standard_bag / videos。
- state.json："samples" 列表，条目键 timestamp_unix_ms / path / front_md5 /
  {front,left,right}_ts_unix_ms / {front,left,right}_ts_source /
  {front,left,right}_seq（recordings._sample_frame_meta；*_seq = hub 按流单调
  自增的帧身份，camera_duplicate_frames 的判据，旧包缺该键）。
- frames/<sample path>/camera_{front,left,right}.jpg（RECORD_CAMERA_FILES）。
  编码成功后 _strip_encoded_camera_jpegs 会删掉这些 JPEG，此时帧数以
  manifest.videos[cam].frames 扣除 placeholder_frames 为准。
- native_episode.json：frames[].state.{left,right}.{end_pose,joints_pos,
  joints_vel,joints_cur}（recordings._write_native_episode；2026-10-26 起的
  新包改为 frames[].sample 引用 sample.json、不再内嵌 state，此时逐帧 state
  回退读 sample.json）。
- cerebellum_<task_id>.tar：standard_bag.build_standard_bag 产物。

硬约束：只用标准库；只读包目录，绝不写文件；任何输入都不抛异常（顶层
validate_package 与各校验器都做了兜底）。阈值与开关全部走环境变量并在
CEREBELLUM_VALIDATE_* 命名空间下给默认值，见各函数 docstring。
"""

import functools
import hashlib
import json
import os
import time

SCHEMA = "cerebellum-package-validation"
SCHEMA_VERSION = 1

# 对齐 recordings.RECORD_CAMERA_NAMES / RECORD_CAMERA_FILES：本模块刻意不
# import recordings（那会牵进第三方运行时），常量在此逐字对齐并加注释锁定。
RECORD_CAMERA_NAMES = ("front", "left", "right")
RECORD_CAMERA_FILES = {
    "front": "camera_front.jpg",
    "left": "camera_left.jpg",
    "right": "camera_right.jpg",
}

# 厂商缺省：camera_frame_count max_shortage_pct=5.0；topic_freq_monitor
# alarm_threshold_pct=5.0、nominal=相机 30Hz；static_detector 以连续静止判定。
DEFAULT_MAX_SHORTAGE_PCT = 5.0
DEFAULT_CONSISTENCY_PCT = 5.0
DEFAULT_STATIC_RATIO = 0.9
DEFAULT_SAMPLE_HZ = 30.0
DEFAULT_SAMPLE_RATE_PCT = 5.0
# 逐路重复帧比例上限：与厂商 max_shortage_pct 同档（5%）。左右腕重复帧是
# 「该路真实新帧率低于样本率」的直接读数，不是错误——只报 warning。
DEFAULT_DUPLICATE_PCT = 5.0
# 三视角配对偏差 p95 上限（毫秒）：40ms ≈ 1.2 帧 @30Hz，比 hub 的同步容差
# （CEREBELLUM_MOTION_CAMERA_SYNC_TOLERANCE_MS，默认 20ms）宽一档——校验器
# 判的是「有没有明显跑偏」，不是复述容差配置。
DEFAULT_SYNC_SKEW_MS = 40.0

# state 里可承载关节/位姿的字段（standard_bag._collect_messages 的读取面）。
_STATE_MOTION_FIELDS = ("end_pose", "joints_pos", "joints_vel", "joints_cur")


# ---------------------------------------------------------------------------
# 基础工具（全部尽力而为，不抛异常）
# ---------------------------------------------------------------------------


def _now_ms():
    return int(time.time() * 1000)


def _int_or_none(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _int_or_zero(value):
    value = _int_or_none(value)
    return value if value is not None else 0


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def _env_bool(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def _validator_enabled(name):
    if not _env_bool("CEREBELLUM_VALIDATE_ENABLED", True):
        return False
    return _env_bool("CEREBELLUM_VALIDATE_" + name.upper(), True)


def _result(ok, level, detail, **extra):
    item = {"ok": bool(ok), "level": level, "detail": str(detail)}
    item.update(extra)
    return item


def _guard(level):
    """校验器外壳：任何内部异常都收敛成失败结果，绝不外抛。"""

    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 校验器不得抛异常
                return _result(
                    False, level,
                    "%s failed: %s: %s" % (fn.__name__, type(exc).__name__, exc))
        return wrapper

    return decorate


def _disabled_result(name, level):
    return _result(True, level, "%s disabled by environment" % name)


def _package_dir(package_dir):
    try:
        path = os.fspath(package_dir)
    except TypeError:
        return None
    if not isinstance(path, str) or not path:
        return None
    return path if os.path.isdir(path) else None


def _missing_package_result(name, package_dir):
    return _result(False, "error",
                   "%s: package directory not found: %r" % (name, package_dir))


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError, TypeError):
        return default


def _read_file_bytes(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return b""


def _load_manifest(package_dir):
    value = _read_json(os.path.join(package_dir, "manifest.json"))
    return value if isinstance(value, dict) else None


def _load_samples(package_dir):
    state = _read_json(os.path.join(package_dir, "state.json"))
    if not isinstance(state, dict):
        return []
    samples = state.get("samples")
    return list(samples) if isinstance(samples, list) else []


def _load_native_episode(package_dir):
    value = _read_json(os.path.join(package_dir, "native_episode.json"))
    return value if isinstance(value, dict) else None


def _ordered_samples(samples):
    items = [s for s in (samples or []) if isinstance(s, dict)]
    return sorted(items, key=lambda s: _int_or_zero(s.get("timestamp_unix_ms")))


def _resolve_sample_path(package_dir, sample, *parts):
    rel = sample.get("path") if isinstance(sample, dict) else None
    if not isinstance(rel, str) or not rel:
        return None
    norm = os.path.normpath(rel)
    if os.path.isabs(norm) or norm == ".." or norm.startswith("../"):
        return None
    return os.path.join(package_dir, norm, *parts)


def _duration_s(samples, manifest):
    if isinstance(manifest, dict):
        value = manifest.get("duration_s")
        try:
            if value is not None:
                return max(0.0, float(value))
        except (TypeError, ValueError):
            pass
        started = _int_or_none(manifest.get("started_at_unix_ms"))
        ended = _int_or_none(manifest.get("ended_at_unix_ms"))
        if started is not None and ended is not None and ended >= started:
            return (ended - started) / 1000.0
    ordered = _ordered_samples(samples)
    if len(ordered) >= 2:
        span = (_int_or_zero(ordered[-1].get("timestamp_unix_ms"))
                - _int_or_zero(ordered[0].get("timestamp_unix_ms")))
        if span > 0:
            return span / 1000.0
    return 0.0


def _video_frames(manifest, camera):
    if not isinstance(manifest, dict):
        return None
    videos = manifest.get("videos")
    if not isinstance(videos, dict):
        return None
    meta = videos.get(camera)
    if not isinstance(meta, dict):
        return None
    frames = _int_or_none(meta.get("frames"))
    if frames is None:
        return None
    placeholders = _int_or_none(meta.get("placeholder_frames", 0))
    if frames < 0 or placeholders is None or not 0 <= placeholders <= frames:
        raise ValueError("invalid video placeholder accounting for " + camera)
    # Encoding padding preserves playback duration, not camera completeness.
    return frames - placeholders


def _camera_frame_counts(package_dir, samples, manifest):
    """每路相机帧数：盘上 camera_*.jpg 数，或编码成功后的 manifest.videos 记账。

    编码成功的那一路 JPEG 已被 recordings._strip_encoded_camera_jpegs 删除，
    此时以 manifest.videos[cam].frames 扣除 placeholder_frames 为准。返回
    (counts, sources)，sources 说明每路取数来源。
    """
    counts = {}
    sources = {}
    for camera in RECORD_CAMERA_NAMES:
        video_count = _video_frames(manifest, camera)
        if video_count is not None:
            counts[camera] = video_count
            sources[camera] = "video"
            continue
        disk = 0
        for sample in samples:
            target = _resolve_sample_path(
                package_dir, sample, RECORD_CAMERA_FILES[camera])
            if target and os.path.isfile(target):
                disk += 1
        counts[camera] = disk
        sources[camera] = "frames"
    return counts, sources


def _unrecorded_camera_result(package_dir, samples, manifest, level):
    """Skip unrequested camera checks, without hiding attempted media capture.

    Missing/invalid flags retain legacy validation. A false flag contradicting
    encoded outputs, camera sample identities, or retained RGB still validates
    those artifacts normally. State and bag checks do not use this opt-out.
    """
    if manifest is None:
        manifest = _load_manifest(package_dir)
    if not isinstance(manifest, dict) or manifest.get("record_video") is not False:
        return None
    if manifest.get("videos"):
        return None
    if samples is None:
        samples = _load_samples(package_dir)
    if not isinstance(samples, (list, tuple)) or any(not isinstance(s, dict) for s in samples):
        return None
    camera_fields = {"front_md5"}
    for camera in RECORD_CAMERA_NAMES:
        camera_fields.update((camera + "_seq", camera + "_ts_unix_ms"))
    if any(camera_fields.intersection(sample) for sample in samples):
        return None
    counts, _ = _camera_frame_counts(package_dir, samples, manifest)
    if any(counts.values()):
        return None
    return _result(True, level, "video recording disabled; camera check not applicable",
                   applicable=False, skipped=True, skip_reason="video_recording_disabled")


def _sample_fingerprint(package_dir, sample):
    """帧指纹：优先 state.json 的 front_md5；缺失时按 front JPEG 字节现算。"""
    stored = sample.get("front_md5") if isinstance(sample, dict) else None
    if isinstance(stored, str) and stored:
        return stored
    target = _resolve_sample_path(
        package_dir, sample, RECORD_CAMERA_FILES["front"])
    if target and os.path.isfile(target):
        return hashlib.md5(_read_file_bytes(target)).hexdigest()
    return ""


def _has_number(values):
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return True
    return False


def _state_has_motion(state):
    """state 里是否存在至少一个非空关节/位姿字段（字段名见 _STATE_MOTION_FIELDS）。"""
    if not isinstance(state, dict):
        return False
    for side in ("left", "right"):
        arm = state.get(side)
        if not isinstance(arm, dict):
            continue
        for field in _STATE_MOTION_FIELDS:
            value = arm.get(field)
            if isinstance(value, (list, tuple)) and _has_number(value):
                return True
    return False


def _iter_states(package_dir, ordered):
    """逐帧 state：优先 native_episode.json 的 frames[].state，缺省回退 sample.json。

    新包的 episode 行只引用 sample.json（不内嵌 state，见
    recordings._write_native_episode），``_iter_states_from_episode`` 会
    如实回 None，这里原样回退到 sample.json 读取。"""
    states = _iter_states_from_episode(package_dir)
    if states is not None:
        yield from states
        return
    for sample in ordered:
        path = _resolve_sample_path(package_dir, sample, "sample.json")
        document = _read_json(path) if path else None
        state = document.get("state") if isinstance(document, dict) else None
        yield state if isinstance(state, dict) else {}


def _iter_states_from_episode(package_dir):
    """episode frames[].state（内嵌写法）→ 可迭代；无 episode/无内嵌 → None。"""
    episode = _load_native_episode(package_dir)
    frames = episode.get("frames") if isinstance(episode, dict) else None
    if not isinstance(frames, list) or not frames:
        return None
    if any(not isinstance(row, dict) or "state" not in row for row in frames):
        return None
    return [row.get("state") if isinstance(row.get("state"), dict) else {}
            for row in frames]


# ---------------------------------------------------------------------------
# 六个校验器（可单独调用；签名统一为 (package_dir, *, samples=None, manifest=None, ...)）
# ---------------------------------------------------------------------------


@_guard("error")
def camera_frame_count(package_dir, *, samples=None, manifest=None,
                       max_shortage_pct=None, sample_hz=None):
    """三路相机帧数 vs 期望帧数；短缺比例严格超过阈值判 error。

    期望帧数优先取 state.json 样本数（一样本一帧），无样本时回退
    duration_s x sample_hz（时长 x 目标帧率）。短缺比例 = (期望-实际)/期望。
    阈值 CEREBELLUM_VALIDATE_MAX_SHORTAGE_PCT（默认 5.0，对齐厂商
    camera_frame_count_validator 的 max_shortage_pct）。
    """
    if not _validator_enabled("camera_frame_count"):
        return _disabled_result("camera_frame_count", "error")
    pkg = _package_dir(package_dir)
    if pkg is None:
        return _missing_package_result("camera_frame_count", package_dir)
    if samples is None:
        samples = _load_samples(pkg)
    if manifest is None:
        manifest = _load_manifest(pkg)
    skipped = _unrecorded_camera_result(pkg, samples, manifest, "error")
    if skipped is not None:
        return skipped
    if max_shortage_pct is None:
        max_shortage_pct = _env_float(
            "CEREBELLUM_VALIDATE_MAX_SHORTAGE_PCT", DEFAULT_MAX_SHORTAGE_PCT)
    if sample_hz is None:
        sample_hz = _env_float(
            "CEREBELLUM_VALIDATE_SAMPLE_HZ", DEFAULT_SAMPLE_HZ)
    if sample_hz <= 0:
        sample_hz = DEFAULT_SAMPLE_HZ

    ordered = _ordered_samples(samples)
    if ordered:
        expected = len(ordered)
        expected_source = "samples"
    else:
        duration = _duration_s([], manifest)
        expected = int(round(duration * sample_hz)) if duration > 0 else 0
        expected_source = "duration_x_hz"

    counts, sources = _camera_frame_counts(pkg, ordered, manifest)
    # Video intentionally excludes selected windows; raw/bag samples do not.
    ranges = ((manifest.get("video") or {}).get("skip") or {}).get("ranges") or []
    kept = sum(not any(isinstance(r.get("start_ms"), int) and isinstance(r.get("end_ms"), int)
                       and r["start_ms"] <= sample["timestamp_unix_ms"] < r["end_ms"]
                       for r in ranges if isinstance(r, dict)) for sample in ordered)
    if ranges and ordered and all(sources[c] == "video" for c in RECORD_CAMERA_NAMES):
        expected = kept
        expected_source = "samples_after_video_skip"
    shortage_pct = {}
    failures = []
    for camera in RECORD_CAMERA_NAMES:
        count = counts[camera]
        shortage = 0.0
        if expected > 0:
            shortage = max(0.0, (expected - count) * 100.0 / expected)
        shortage_pct[camera] = round(shortage, 3)
        if expected > 0 and shortage > max_shortage_pct:
            failures.append(camera)

    if not failures:
        worst = max(shortage_pct.values()) if shortage_pct else 0.0
        detail = ("camera frames ok: counts=%s expected=%d (%s) "
                  "max_shortage=%.2f%%" % (counts, expected, expected_source, worst))
    else:
        detail = ("camera frame shortage exceeds %.2f%%: %s "
                  "(counts=%s expected=%d)" % (
                      max_shortage_pct, ", ".join(failures), counts, expected))
    return _result(not failures, "error", detail,
                   expected=expected, expected_source=expected_source,
                   counts=counts, sources=sources, shortage_pct=shortage_pct,
                   max_shortage_pct=float(max_shortage_pct),
                   failures=failures)


@_guard("error")
def camera_consistency(package_dir, *, samples=None, manifest=None,
                       tolerance_pct=None):
    """三路帧数一致性 / 整路缺失。

    某路帧数为 0 -> error（整路缺失）；三路都有但极差占最大值比例超过
    CEREBELLUM_VALIDATE_CONSISTENCY_PCT（默认 5.0）-> warning。
    """
    if not _validator_enabled("camera_consistency"):
        return _disabled_result("camera_consistency", "error")
    pkg = _package_dir(package_dir)
    if pkg is None:
        return _missing_package_result("camera_consistency", package_dir)
    if samples is None:
        samples = _load_samples(pkg)
    if manifest is None:
        manifest = _load_manifest(pkg)
    skipped = _unrecorded_camera_result(pkg, samples, manifest, "error")
    if skipped is not None:
        return skipped
    if tolerance_pct is None:
        tolerance_pct = _env_float(
            "CEREBELLUM_VALIDATE_CONSISTENCY_PCT", DEFAULT_CONSISTENCY_PCT)

    counts, sources = _camera_frame_counts(pkg, _ordered_samples(samples), manifest)
    missing = [c for c in RECORD_CAMERA_NAMES if counts[c] <= 0]
    if missing:
        return _result(
            False, "error",
            "camera(s) missing entirely: %s (counts=%s)" % (
                ", ".join(missing), counts),
            counts=counts, sources=sources, missing=missing,
            spread_pct=None, tolerance_pct=float(tolerance_pct))

    values = [counts[c] for c in RECORD_CAMERA_NAMES]
    max_v, min_v = max(values), min(values)
    spread = (max_v - min_v) * 100.0 / max_v if max_v else 0.0
    if spread > tolerance_pct:
        return _result(
            False, "warning",
            "camera frame counts differ by %.2f%% > %.2f%% (counts=%s)" % (
                spread, tolerance_pct, counts),
            counts=counts, sources=sources, missing=[],
            spread_pct=round(spread, 3), tolerance_pct=float(tolerance_pct))
    return _result(
        True, "warning", "camera counts consistent: %s" % counts,
        counts=counts, sources=sources, missing=[],
        spread_pct=round(spread, 3), tolerance_pct=float(tolerance_pct))


@_guard("warning")
def camera_duplicate_frames(package_dir, *, samples=None, manifest=None,
                            tolerance_pct=None):
    """逐路**重复帧**比例（左右腕「看着不到 30fps」的可对账数字，2026-09）。

    为什么需要它：录制链是「front 帧沿触发 + 左右腕最近邻配对」的 latest-wins
    采样器——样本只在 front 流序号前进时创建（motion/replay.py 的 _capture），
    左右腕取「离 front 头戳最近且 |Δ|≤CEREBELLUM_MOTION_CAMERA_SYNC_TOLERANCE_MS
    （默认 80ms）」的那一帧并随即锁死，此后不再复查。腕部流该区间没前进（丢帧/
    降速/突发晚到）时，相邻样本会存进**同一张腕部图**——mp4 里就是画面停一拍。
    而 camera_frame_count 拿样本数当期望帧数、static_frames 只看 front 指纹，
    三路帧数恒相等 ⇒ 这种重复此前**在包里检不出来**，只能靠肉眼。

    判据：逐路读 samples[] 的帧身份 `<cam>_seq`（hub 按流单调自增的序号，
    recordings._sample_frame_meta 落档）；旧包无序号时退回 `<cam>_ts_unix_ms`
    相等判重（宁缺勿假：两路都缺 → 该路不参与判定）。重复比例 = 相邻同身份
    对数 / 相邻对数；超过 CEREBELLUM_VALIDATE_DUPLICATE_PCT（默认 5.0，与
    厂商 max_shortage_pct 同档）→ warning。**恒为 warning 级**：重复帧是数据
    质量信号，绝不让一个已经录好的包因此回滚（同本模块的既有纪律）。

    三路都拿不到身份（老 motion/SDK 回落路径不填序号）→ 判不适用（ok）。
    """
    if not _validator_enabled("camera_duplicate_frames"):
        return _disabled_result("camera_duplicate_frames", "warning")
    pkg = _package_dir(package_dir)
    if pkg is None:
        return _missing_package_result("camera_duplicate_frames", package_dir)
    if samples is None:
        samples = _load_samples(pkg)
    skipped = _unrecorded_camera_result(pkg, samples, manifest, "warning")
    if skipped is not None:
        return skipped
    if tolerance_pct is None:
        tolerance_pct = _env_float(
            "CEREBELLUM_VALIDATE_DUPLICATE_PCT", DEFAULT_DUPLICATE_PCT)

    ordered = _ordered_samples(samples)
    per_camera = {}
    for cam in RECORD_CAMERA_NAMES:
        seq_key = "%s_seq" % cam
        ts_key = "%s_ts_unix_ms" % cam
        identity = []
        source = None
        for sample in ordered:
            seq = _int_or_none(sample.get(seq_key))
            if seq:
                identity.append(("seq", seq))
                source = source or "seq"
                continue
            stamp = _int_or_none(sample.get(ts_key))
            identity.append(("ts", stamp) if stamp else None)
        known = [item for item in identity if item is not None]
        if len(known) < 2:
            per_camera[cam] = {"identity": None, "pairs": 0, "repeats": 0,
                               "repeat_pct": None, "longest_run": 0}
            continue
        if source is None:
            source = "ts"
        pairs = 0
        repeats = 0
        longest = 0
        run = 0
        previous = None
        for item in identity:
            if item is None:
                previous = None
                continue
            if previous is not None:
                pairs += 1
                if item == previous:
                    repeats += 1
                    run += 1
                    longest = max(longest, run)
                else:
                    run = 0
            previous = item
        per_camera[cam] = {
            "identity": source,
            "pairs": pairs,
            "repeats": repeats,
            "repeat_pct": round(repeats * 100.0 / pairs, 3) if pairs else None,
            "longest_run": longest,
        }

    measured = {cam: item for cam, item in per_camera.items()
                if item["repeat_pct"] is not None}
    if not measured:
        return _result(
            True, "warning",
            "no per-camera frame identity in state.json samples[] "
            "(old motion service / SDK fallback path) — duplicate check skipped",
            cameras=per_camera, tolerance_pct=float(tolerance_pct),
            worst_camera=None, worst_pct=None)
    worst_camera, worst = max(
        measured.items(), key=lambda pair: pair[1]["repeat_pct"])
    if worst["repeat_pct"] > tolerance_pct:
        return _result(
            False, "warning",
            "camera %s repeats the previous frame on %.2f%% of adjacent samples "
            "> %.2f%% (longest run %d) — that track is below the sample rate"
            % (worst_camera, worst["repeat_pct"], tolerance_pct,
               worst["longest_run"]),
            cameras=per_camera, tolerance_pct=float(tolerance_pct),
            worst_camera=worst_camera, worst_pct=worst["repeat_pct"])
    return _result(
        True, "warning",
        "per-camera duplicate frames within tolerance (worst %s %.2f%%)"
        % (worst_camera, worst["repeat_pct"]),
        cameras=per_camera, tolerance_pct=float(tolerance_pct),
        worst_camera=worst_camera, worst_pct=worst["repeat_pct"])


@_guard("warning")
def camera_sync_skew(package_dir, *, samples=None, manifest=None,
                     tolerance_ms=None):
    """三视角**配对偏差**分位（2026-09 现场「三视角时间帧没对齐」的对账数字）。

    录制链的配对规则（motion/camera_hub.py 的 _select_locked）：锚 = 最新 front
    帧，左右腕 = 全历史里 |Δ头戳| 最小者，且必须落在
    `CEREBELLUM_MOTION_CAMERA_SYNC_TOLERANCE_MS` 之内。所以「三视角对齐」这件事
    在数据层的唯一读数就是**每个样本的 |腕−前视| 头戳差**——而这个差此前只出现
    在 watcher 判定行的注释里（实测 p50=12ms / max=43ms），包里没有任何汇总。

    判据：逐样本读 samples[] 的 `{front,left,right}_ts_unix_ms`（recordings.
    _sample_frame_meta 落档），算 |left−front| 与 |right−front| 的 p50/p95/max；
    p95 超过 CEREBELLUM_VALIDATE_SYNC_SKEW_MS（默认 40ms ≈ 1.2 帧 @30Hz）→
    warning。**恒 warning 级**：配对偏差是数据质量信号（三路本就是异步相机，
    不可能恒零），绝不让一个已经录好的包因此回滚。

    无头戳（旧 motion 或 SDK 回落路径不填）→ 判不适用（ok）。"""
    if not _validator_enabled("camera_sync_skew"):
        return _disabled_result("camera_sync_skew", "warning")
    pkg = _package_dir(package_dir)
    if pkg is None:
        return _missing_package_result("camera_sync_skew", package_dir)
    if samples is None:
        samples = _load_samples(pkg)
    skipped = _unrecorded_camera_result(pkg, samples, manifest, "warning")
    if skipped is not None:
        return skipped
    if tolerance_ms is None:
        tolerance_ms = _env_float(
            "CEREBELLUM_VALIDATE_SYNC_SKEW_MS", DEFAULT_SYNC_SKEW_MS)

    deltas = {cam: [] for cam in RECORD_CAMERA_NAMES if cam != "front"}
    for sample in _ordered_samples(samples):
        front = _int_or_none(sample.get("front_ts_unix_ms"))
        if not front:
            continue
        for cam in deltas:
            stamp = _int_or_none(sample.get("%s_ts_unix_ms" % cam))
            if stamp:
                deltas[cam].append(abs(stamp - front))

    measured = {cam: _percentiles(values) for cam, values in deltas.items()
                if values}
    if not measured:
        return _result(
            True, "warning",
            "no per-camera header stamps in state.json samples[] "
            "(old motion service / SDK fallback path) — sync skew check skipped",
            cameras={}, tolerance_ms=float(tolerance_ms),
            worst_camera=None, worst_p95_ms=None)
    worst_camera, worst = max(
        measured.items(), key=lambda pair: pair[1]["p95_ms"])
    if worst["p95_ms"] > tolerance_ms:
        return _result(
            False, "warning",
            "camera %s p95 pairing skew %.1fms > %.1fms (max %.1fms over %d "
            "samples) — that view was paired to a stale frame"
            % (worst_camera, worst["p95_ms"], tolerance_ms, worst["max_ms"],
               worst["count"]),
            cameras=measured, tolerance_ms=float(tolerance_ms),
            worst_camera=worst_camera, worst_p95_ms=worst["p95_ms"])
    return _result(
        True, "warning",
        "three-view pairing skew within tolerance (worst %s p95 %.1fms)"
        % (worst_camera, worst["p95_ms"]),
        cameras=measured, tolerance_ms=float(tolerance_ms),
        worst_camera=worst_camera, worst_p95_ms=worst["p95_ms"])


def _percentiles(values):
    """升序样本的 p50/p95/max/count（纯标准库；值域是毫秒整数差）。"""
    ordered = sorted(values)
    count = len(ordered)

    def pick(q):
        index = min(count - 1, int(count * q))
        return round(float(ordered[index]), 3)

    return {"count": count, "p50_ms": pick(0.5), "p95_ms": pick(0.95),
            "max_ms": round(float(ordered[-1]), 3)}


@_guard("error")
def topic_semantic(package_dir, *, samples=None, manifest=None):
    """samples 时间戳/路径存在 + state 关节/位姿至少一帧非空。

    对齐厂商 topic_semantic_validator 的「消息存在性」语义：samples 每条的
    timestamp_unix_ms 与 path 必须存在；state 里
    state.{left,right}.{end_pose,joints_pos,joints_vel,joints_cur} 至少一帧
    有非空数值（字段名以 recordings.py / standard_bag.py 实际读取为准）。
    未勾选录制的包（manifest.record_video 假）没有样本，判不适用。
    """
    if not _validator_enabled("topic_semantic"):
        return _disabled_result("topic_semantic", "error")
    pkg = _package_dir(package_dir)
    if pkg is None:
        return _missing_package_result("topic_semantic", package_dir)
    if samples is None:
        samples = _load_samples(pkg)
    if manifest is None:
        manifest = _load_manifest(pkg)
    record_video = bool(manifest.get("record_video")) if isinstance(manifest, dict) else False

    ordered = _ordered_samples(samples)
    if not ordered:
        if isinstance(manifest, dict) and not record_video:
            return _result(
                True, "error",
                "video recording disabled; no samples to validate",
                samples_total=0, missing_timestamp=0, missing_path=0,
                state_frames=0, state_nonempty=0)
        return _result(
            False, "error", "state.json has no samples",
            samples_total=0, missing_timestamp=0, missing_path=0,
            state_frames=0, state_nonempty=0)

    bad_ts = [i for i, s in enumerate(ordered)
              if _int_or_none(s.get("timestamp_unix_ms")) is None]
    bad_path = [i for i, s in enumerate(ordered)
                if not (isinstance(s.get("path"), str) and s.get("path"))]
    state_frames = 0
    state_nonempty = 0
    for state in _iter_states(pkg, ordered):
        state_frames += 1
        if _state_has_motion(state):
            state_nonempty += 1

    problems = []
    if bad_ts:
        problems.append("%d sample(s) missing timestamp_unix_ms" % len(bad_ts))
    if bad_path:
        problems.append("%d sample(s) missing path" % len(bad_path))
    if state_frames == 0:
        problems.append("no sample state found (native_episode.json / sample.json)")
    elif state_nonempty == 0:
        problems.append(
            "no non-empty joint/pose state in %d frame(s)" % state_frames)

    detail = ("samples=%d timestamps_ok=%d paths_ok=%d state_frames=%d "
              "state_nonempty=%d" % (
                  len(ordered), len(ordered) - len(bad_ts),
                  len(ordered) - len(bad_path), state_frames, state_nonempty))
    if problems:
        detail = "; ".join(problems) + " (" + detail + ")"
    return _result(not problems, "error", detail,
                   samples_total=len(ordered),
                   missing_timestamp=len(bad_ts), missing_path=len(bad_path),
                   bad_timestamp_indices=bad_ts[:20],
                   bad_path_indices=bad_path[:20],
                   state_frames=state_frames, state_nonempty=state_nonempty)


@_guard("warning")
def static_frames(package_dir, *, samples=None, manifest=None,
                  ratio_threshold=None):
    """连续相同帧占比过高 -> warning（厂商 static_detector 思路）。

    指纹优先取 state.json samples[].front_md5
    （recordings._sample_frame_meta 写入，md5(base64(front JPEG))[:8]）；缺失
    时按 camera_front.jpg 字节现算。占比 = 相邻相同指纹对数 / 相邻可比对数。
    阈值 CEREBELLUM_VALIDATE_STATIC_RATIO（默认 0.9）。
    """
    if not _validator_enabled("static_frames"):
        return _disabled_result("static_frames", "warning")
    pkg = _package_dir(package_dir)
    if pkg is None:
        return _missing_package_result("static_frames", package_dir)
    if samples is None:
        samples = _load_samples(pkg)
    skipped = _unrecorded_camera_result(pkg, samples, manifest, "warning")
    if skipped is not None:
        return skipped
    if ratio_threshold is None:
        ratio_threshold = _env_float(
            "CEREBELLUM_VALIDATE_STATIC_RATIO", DEFAULT_STATIC_RATIO)

    ordered = _ordered_samples(samples)
    prints = [_sample_fingerprint(pkg, sample) for sample in ordered]
    usable = [p for p in prints if p]
    if len(usable) < 2:
        return _result(
            True, "warning",
            "not enough frame fingerprints to assess (n=%d)" % len(usable),
            samples_total=len(ordered), fingerprints=len(usable),
            identical_pairs=0, pairs=0, ratio=0.0,
            longest_run=0, ratio_threshold=float(ratio_threshold))

    identical = 0
    pairs = 0
    longest = 1
    current = 1
    previous = None
    for fingerprint in prints:
        if not fingerprint:
            previous = None
            current = 1
            continue
        if previous is not None:
            pairs += 1
            if fingerprint == previous:
                identical += 1
                current += 1
                if current > longest:
                    longest = current
            else:
                current = 1
        previous = fingerprint

    ratio = identical / pairs if pairs else 0.0
    if ratio > ratio_threshold:
        detail = ("repeated consecutive frames %.1f%% > %.1f%% "
                  "(n=%d longest_run=%d)" % (
                      ratio * 100, ratio_threshold * 100,
                      len(usable), longest))
    else:
        detail = ("consecutive frame repetition %.1f%% <= %.1f%% (n=%d)" % (
            ratio * 100, ratio_threshold * 100, len(usable)))
    return _result(ratio <= ratio_threshold, "warning", detail,
                   samples_total=len(ordered), fingerprints=len(usable),
                   identical_pairs=identical, pairs=pairs,
                   ratio=round(ratio, 4), longest_run=longest,
                   ratio_threshold=float(ratio_threshold))


@_guard("warning")
def sample_rate(package_dir, *, samples=None, manifest=None, target_hz=None,
                tolerance_pct=None):
    """实测采样率 vs 目标 30Hz 偏差过大 -> warning（厂商 topic_freq_monitor）。

    实测率 = (n-1) x 1000 / (末样本时刻 - 首样本时刻)。目标
    CEREBELLUM_VALIDATE_SAMPLE_HZ（默认 30.0），偏差阈值
    CEREBELLUM_VALIDATE_SAMPLE_RATE_PCT（默认 5.0）。
    """
    if not _validator_enabled("sample_rate"):
        return _disabled_result("sample_rate", "warning")
    pkg = _package_dir(package_dir)
    if pkg is None:
        return _missing_package_result("sample_rate", package_dir)
    if samples is None:
        samples = _load_samples(pkg)
    if target_hz is None:
        target_hz = _env_float("CEREBELLUM_VALIDATE_SAMPLE_HZ", DEFAULT_SAMPLE_HZ)
    if tolerance_pct is None:
        tolerance_pct = _env_float(
            "CEREBELLUM_VALIDATE_SAMPLE_RATE_PCT", DEFAULT_SAMPLE_RATE_PCT)
    if target_hz <= 0:
        target_hz = DEFAULT_SAMPLE_HZ

    ordered = _ordered_samples(samples)
    if len(ordered) < 2:
        return _result(
            True, "warning",
            "not enough samples to measure rate (n=%d)" % len(ordered),
            samples=len(ordered), measured_hz=None, target_hz=float(target_hz),
            deviation_pct=None, tolerance_pct=float(tolerance_pct))

    span = (_int_or_zero(ordered[-1].get("timestamp_unix_ms"))
            - _int_or_zero(ordered[0].get("timestamp_unix_ms")))
    if span <= 0:
        return _result(
            False, "warning",
            "sample timestamps are not increasing; rate unmeasurable (n=%d)" % len(ordered),
            samples=len(ordered), measured_hz=None, target_hz=float(target_hz),
            deviation_pct=None, tolerance_pct=float(tolerance_pct))

    measured = (len(ordered) - 1) * 1000.0 / span
    deviation = abs(measured - target_hz) * 100.0 / target_hz
    ok = deviation <= tolerance_pct
    detail = ("measured=%.3fHz target=%.3fHz deviation=%.2f%% (n=%d)" % (
        measured, target_hz, deviation, len(ordered)))
    if not ok:
        detail = ("sample rate deviation %.2f%% > %.2f%%: %s" % (
            deviation, tolerance_pct, detail))
    return _result(ok, "warning", detail,
                   samples=len(ordered), measured_hz=round(measured, 3),
                   target_hz=float(target_hz), deviation_pct=round(deviation, 3),
                   tolerance_pct=float(tolerance_pct))


@_guard("error")
def standard_bag(package_dir, *, samples=None, manifest=None):
    """manifest.standard_bag.ok=false 或 tar 缺失 -> error。

    samples 只是统一调用约定（顶层逐校验器同参传入），本校验器不使用。

    standard_bag 键不存在 = 未导出（未勾录制 / 关掉导出）：不适用，判通过。
    tar 路径只取 manifest 记账文件名的 basename，不做目录逃逸。
    """
    if not _validator_enabled("standard_bag"):
        return _disabled_result("standard_bag", "error")
    pkg = _package_dir(package_dir)
    if pkg is None:
        return _missing_package_result("standard_bag", package_dir)
    if manifest is None:
        manifest = _load_manifest(pkg)
    if not isinstance(manifest, dict):
        return _result(True, "error",
                       "manifest.json missing; standard bag not assessable")
    meta = manifest.get("standard_bag")
    if not isinstance(meta, dict):
        if (manifest.get("bag_export") or {}).get("mode") == "on_demand":
            return _result(True, "error", "standard bag export available on demand")
        return _result(True, "error",
                       "standard_bag not recorded (not applicable)")
    if not meta.get("ok"):
        return _result(
            False, "error",
            "standard bag export failed: %s" % (meta.get("error") or "unknown error"),
            standard_bag=meta, tar=None)
    file_name = meta.get("file")
    if not isinstance(file_name, str) or not file_name:
        return _result(
            False, "error",
            "standard bag marked ok but manifest has no file name",
            standard_bag=meta, tar=None)
    base = os.path.basename(file_name)
    tar_path = os.path.join(pkg, base)
    if not os.path.isfile(tar_path):
        return _result(
            False, "error", "standard bag tar missing: %s" % base,
            standard_bag=meta, tar=base)
    size = os.path.getsize(tar_path)
    if size <= 0:
        return _result(
            False, "error", "standard bag tar is empty: %s" % base,
            standard_bag=meta, tar=base, size_bytes=0)
    return _result(
        True, "error", "standard bag ok: %s (%d bytes)" % (base, size),
        standard_bag=meta, tar=base, size_bytes=size)


_VALIDATORS = (
    ("camera_frame_count", camera_frame_count),
    ("camera_consistency", camera_consistency),
    ("camera_duplicate_frames", camera_duplicate_frames),
    ("camera_sync_skew", camera_sync_skew),
    ("topic_semantic", topic_semantic),
    ("static_frames", static_frames),
    ("sample_rate", sample_rate),
    ("standard_bag", standard_bag),
)


def validate_package(package_dir, *, task_id=None, manifest=None):
    """录制包质量校验入口：返回汇总报告，任何输入都不抛异常。

    返回 dict 固定含 schema / schema_version / checked_ms（本次校验耗时毫秒）/
    ok / warnings / validators；validators 为全部校验器结果，每项
    {ok, level(error|warning), detail, ...}。ok = 没有 error 级校验失败；
    warnings 汇总所有未通过校验器的 "name: detail"。
    """
    started = _now_ms()
    pkg = _package_dir(package_dir)
    if manifest is None and pkg is not None:
        manifest = _load_manifest(pkg)
    if not isinstance(manifest, dict):
        manifest = None
    samples = _load_samples(pkg) if pkg is not None else []

    validators = {}
    for name, fn in _VALIDATORS:
        try:
            result = fn(pkg if pkg is not None else package_dir,
                        samples=samples, manifest=manifest)
        except Exception as exc:  # noqa: BLE001 - 外壳再兜一层
            result = _result(
                False, "error",
                "%s failed: %s: %s" % (name, type(exc).__name__, exc))
        if not isinstance(result, dict):
            result = _result(False, "error", "%s returned no result" % name)
        validators[name] = result

    warnings = []
    for name, result in validators.items():
        if not result.get("ok"):
            warnings.append("%s: %s" % (name, result.get("detail", "")))
    ok = not any((not r.get("ok")) and r.get("level") == "error"
                 for r in validators.values())

    resolved_task_id = task_id
    if resolved_task_id is None and isinstance(manifest, dict):
        resolved_task_id = manifest.get("task_id")
    try:
        display_dir = os.fspath(package_dir)
    except TypeError:
        display_dir = str(package_dir)
    if not isinstance(display_dir, str):
        display_dir = str(display_dir)

    return {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "checked_ms": max(0, _now_ms() - started),
        "checked_at_unix_ms": _now_ms(),
        "task_id": resolved_task_id,
        "package_dir": display_dir,
        "ok": bool(ok),
        "warnings": warnings,
        "validators": validators,
    }
