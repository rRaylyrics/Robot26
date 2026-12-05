"""Agent 面（GET /agent-surface、POST /agent-surface/write）的契约测试。

验收点（与 docs/reference/PLATFORM_MCP.md 的三块设计一一对应）：

* 一次读覆盖「页面上能看到的一切」：sections 全集可独立调用，单节失败不拖垮整体；
* 一次写覆盖「页面上能改的一切」：多域变更在一个租约内提交，失败参数级回滚；
* 体积预算超限时明确降级（写 warnings），不静默截断；
* 未知 section / path 在**任何写入发生之前**就被挡住。

导入顺序很重要：``sys.path`` 里必须让 ``cerebellum/platform`` 排在 ``motion/``
之前，否则 ``import server`` 会命中 motion 包的服务器模块（同名）。既有测试
（test_ops_domain.py）用的就是同一种前置写法。
"""
from __future__ import annotations

import pathlib
import sys
import time

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
sys.path.insert(0, str(PLATFORM))

import control_plane  # noqa: E402,F401  (must precede server: see module docstring)
import server  # noqa: E402
from domains import agent_surface  # noqa: E402


def test_platform_host_is_the_real_runtime():
    """Guard the import contract this module depends on."""
    assert hasattr(server, "_settings_snapshot"), getattr(server, "__file__", None)


def read(**params):
    payload, code = agent_surface.platform_read_payload(params)
    assert code == 200
    return payload


@pytest.fixture(autouse=True)
def _start_observation_stream():
    """Keep the module-level observation stream pinned to `running`.

    读取 overview/settings 会让平台的观测缓存线程在自己的测试数据根下自行
    启动。它会跨测试文件存活，把 /healthz 载荷顶过 gzip 阈值（4KB），从而让
    无关的 gzip 用例按文件顺序偶发失败。这里先把它启动好，测试结束再停回
    初始状态——被测行为不受影响，跨文件隔离得以保证。
    """
    stream = server._observation_stream()
    was_running = bool((stream.stats() or {}).get("running"))
    if not was_running:
        stream.start()
    yield
    if not was_running:
        try:
            stream.stop()
        except Exception:  # noqa: BLE001 - teardown must never fail the test
            pass
        # 缓存的错误文本会随 status 快照外泄（可达数 KB）：本夹具启动的那次
        # 抓取注定连不上测试机，收尾时清掉，保持跨文件载荷大小稳定。
        try:
            stream._last_error = None  # noqa: SLF001 - test isolation only
        except Exception:  # noqa: BLE001
            pass


def write(changes, **params):
    payload, code = agent_surface.platform_write_payload({"changes": changes, **params})
    return payload, code


def test_every_declared_section_is_readable():
    for name in agent_surface.READ_SECTIONS:
        payload = read(sections=name)
        assert list(payload["sections"]) == [name], name
        assert "ok" in payload
    payload = read(sections="all")
    assert list(payload["sections"]) == list(agent_surface.READ_SECTIONS)
    assert payload["warnings"] == [], payload["warnings"]


def test_all_sections_alias_and_stable_order():
    payload = read(sections="rap,settings,overview")
    assert list(payload["sections"]) == ["overview", "settings", "rap"]


def test_unknown_section_is_rejected_before_any_work():
    with pytest.raises(agent_surface._SurfaceError) as excinfo:
        read(sections="nope")
    assert "未知 section" in str(excinfo.value)


def test_settings_section_reports_metadata_and_secrets():
    payload = read(sections="settings", detail="full")
    body = payload["sections"]["settings"]
    assert body["count"] > 50
    sample = next(iter(body["values"].values()))
    assert {"kind", "label", "panel", "secret"} <= set(sample)
    assert body["specs"], "detail=full must carry the param registry"
    for key, row in body["values"].items():
        if row["secret"]:
            assert row["value"] is None, key


def test_overview_is_one_call_snapshot_with_hint():
    payload = read()
    overview = payload["sections"]["overview"]
    assert overview["status"]["ok"]
    assert "ui_config" in overview and "registries" in overview
    assert overview["registries"]["system0"]["ok"]
    assert payload["hint"]


def test_budget_degrades_explicitly():
    payload = read(sections="settings,tasks", budget_bytes=4096)
    assert payload["truncated"] is True  # 任务历史被截短
    assert any("budget_bytes" in item for item in payload["warnings"])


def test_vla_register_detects_saves_and_returns_model_id_in_one_write(monkeypatch):
    from data_sources import vla_registry

    default = {"id": "original", "uri": "ws://original.example.test", "transport": "harrix-msgpack"}
    rows = {"original": default}
    probes = []
    saved = []
    uri = "wss://new-model.example.test/action"
    monkeypatch.setattr(server, "_vla_backends",
                        lambda: {"default": "original", "options": list(rows.values()), "by_id": rows})
    monkeypatch.setattr(vla_registry, "probe_api_key", lambda _req: "test-credential")

    def probe(address, transport, **params):
        probes.append((address, transport, params))
        return {"ok": True, "transport": "wallx-public-v2", "api_key": "test-credential"}

    def upsert(entry):
        rows[entry["id"]] = entry
        saved.append(entry)
        return entry

    monkeypatch.setattr(server, "_probe_vla_endpoint", probe)
    monkeypatch.setattr(server, "_upsert_vla_backend", upsert)
    changes = [{"path": "vla.register", "value": {"uri": uri}}]
    payload, status = write(changes)
    assert status == 200
    receipt = payload["committed"][0]["result"]
    assert receipt == {"ok": True, "reused": False, "backend": {
        "id": saved[0]["id"], "label": "new-model.example.test", "transport": "wallx-public-v2"}}
    assert len(probes) == 1
    assert probes[0][:2] == (uri, "auto")
    assert probes[0][2]["api_key"] == "test-credential"
    assert "test-credential" not in str(payload)

    duplicate, status = write(changes)
    assert status == 200 and duplicate["committed"][0]["result"]["reused"]
    assert len(probes) == len(saved) == 1
    assert duplicate["changed"] == []

    choices = read(sections="vla")["sections"]["vla"]
    assert choices["default"] == "original"
    assert {row["id"] for row in choices["options"]} == set(rows)


def test_vla_register_failed_probe_does_not_save(monkeypatch):
    from data_sources import vla_registry

    def unexpected_save(_entry):
        pytest.fail("failed probe must not write the registry")

    monkeypatch.setattr(server, "_vla_backends", lambda: {"options": [], "by_id": {}})
    monkeypatch.setattr(vla_registry, "probe_api_key", lambda _req: "test-credential")
    monkeypatch.setattr(server, "_probe_vla_endpoint", lambda *args, **kwargs:
                        {"ok": False, "error": "upstream refused test-credential"})
    monkeypatch.setattr(server, "_upsert_vla_backend", unexpected_save)
    payload, status = write([{"path": "vla.register", "value": {"uri": "ws://new.example.test"}}])
    assert status == 422
    assert payload["code"] == "vla_probe_failed"
    assert "upstream refused [redacted]" in payload["error"]
    assert payload["committed"] == []


def test_write_applies_and_reports_before_after():
    payload, code = write([{"path": "settings.judge_interval_s", "value": 0.4}])
    assert code == 200 and payload["ok"]
    changed = payload["changed"][0]
    assert changed["path"] == "settings.judge_interval_s"
    assert changed["after"] == 0.4
    assert changed["applies"] == "now"
    assert payload["lease"]["auto"] is True and payload["lease"]["released"] is True
    current = read(sections="settings")["sections"]["settings"]["values"]["judge_interval_s"]["value"]
    assert current == 0.4


def test_write_merges_nested_objects_and_reports_the_stored_value():
    payload, code = write([{"path": "settings.monitor_params",
                            "merge": {"interval_s": 2.0}}])
    assert code == 200 and payload["ok"]
    changed = payload["changed"][0]
    assert changed["path"] == "settings.monitor_params"
    assert changed["after"]["interval_s"] == 2.0

def test_coupled_settings_commit_as_one_atomic_patch():
    from data_sources import settings_store
    old_snapshot = settings_store._settings_snapshot()
    old_secrets = dict(settings_store._settings_secrets)
    old_revision = settings_store.settings_revision()
    old_disk = (settings_store.json_store.read_dict(settings_store.SETTINGS_PATH)
                if hasattr(settings_store, "json_store") else None)
    try:
        settings_store._post_settings({
            "monitor_vlm_base_url": "", "monitor_vlm_model": ""})
        marker = "sk-surface-synthetic-0123456789"
        payload, code = write([
            {"path": "settings.monitor_vlm_base_url", "value": "http://monitor.test/v1"},
            {"path": "settings.monitor_vlm_model", "value": "monitor-model"},
            {"path": "settings.monitor_vlm_api_key", "value": marker},
            {"path": "settings.monitor", "value": "mid_term"},
        ])
        assert code == 200, payload
        saved = settings_store._settings_snapshot()
        assert saved["monitor_vlm_base_url"] == "http://monitor.test/v1"
        assert saved["monitor_vlm_model"] == "monitor-model"
        assert marker not in __import__("json").dumps(payload)
    finally:
        with settings_store.SETTINGS_LOCK:
            settings_store._settings.clear()
            settings_store._settings.update(old_snapshot)
            settings_store._settings_secrets.clear()
            settings_store._settings_secrets.update(old_secrets)
        if old_disk is not None:
            settings_store._write_settings({
                key: value for key, value in old_disk.items()
                if key not in settings_store.SETTINGS_SECRET_KEYS})
        settings_store._write_secrets(old_secrets)
        settings_store._settings_revision = old_revision


def test_write_rejects_unknown_path_and_invalid_value_before_touching_anything():
    payload, code = write([{"path": "settings.enforce_stop", "value": True},
                           {"path": "bogus.x", "value": 1}])
    assert code == 400 and payload["ok"] is False
    assert payload["committed"] == []
    payload, code = write([{"path": "settings.judge_interval_s", "value": 99}])
    assert code == 400 and payload["code"] == "invalid_settings"


def test_write_rolls_back_parameter_changes_when_a_later_change_fails(monkeypatch):
    """跨域事务：第 1 项成功、第 2 项失败 → 第 1 项必须被回滚。

    第二项的失败用注入的 _write_ui 制造（合法域、合法形状，仅模拟执行失败），
    这样验证的是回滚路径本身，不牵动任何真实注册表或设备状态。
    """
    from domains import agent_surface as surface

    # 先把目标键置成确定值，回滚断言才有明确参照（与测试执行顺序无关）。
    seed, seed_code = write([{"path": "settings.judge_interval_s", "value": 0.4}])
    assert seed_code == 200 and seed["ok"]
    before = read(sections="settings")["sections"]["settings"]["values"]["judge_interval_s"]["value"]
    assert before == 0.4

    def failing_ui(change):
        raise surface._SurfaceError("模拟第二项失败", code="simulated_failure")

    # 工具函数通过 globals()[_write_<domain>] 解析处理函数，因此替换模块符号即可。
    monkeypatch.setitem(surface.__dict__, "_write_ui", failing_ui)
    payload, code = write([{"path": "settings.judge_interval_s", "value": 0.8},
                           {"path": "ui.prefs.asr_enabled", "value": True}])
    assert code >= 400 and payload["rolled_back"] is True
    assert payload["failed_index"] == 1
    after = read(sections="settings")["sections"]["settings"]["values"]["judge_interval_s"]["value"]
    assert after == before, (after, before)


def test_validate_only_never_writes():
    before = read(sections="settings")["sections"]["settings"]["values"]["judge_interval_s"]["value"]
    payload, code = write([{"path": "settings.judge_interval_s", "value": 0.9}],
                          validate_only=True)
    assert code == 200 and payload["committed"] == []
    after = read(sections="settings")["sections"]["settings"]["values"]["judge_interval_s"]["value"]
    assert after == before


def test_rap_section_comes_from_the_registry_without_describe():
    payload = read(sections="rap")
    body = payload["sections"]["rap"]
    assert body["summary"] is True
    assert "registry" in body and "delivered_tools" in body


def _fake_jpeg(width: int, height: int, color: tuple) -> str:
    """A tiny real JPEG (base64) so the inline path is exercised for real."""
    import base64
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="JPEG", quality=70)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _install_frames(monkeypatch, count: int = 3):
    """Install N synthetic cameras (N decides how many image blocks must appear)."""
    colours = [(10, 40, 10), (40, 10, 10), (10, 10, 40), (30, 30, 10), (10, 30, 30)]
    images = [
        {"stream_id": f"camera_{index}", "frame_id": f"f-{index}",
         "media_type": "image/jpeg", "timestamp_unix_ms": 1000 + index,
         "byte_length": 900, "base64": _fake_jpeg(320, 240, colours[index % len(colours)])}
        for index in range(count)
    ]
    monkeypatch.setattr(server, "_obs_payload",
                        lambda include_images=True, force_fresh=False: {
                            "observation_id": "obs-1", "captured_at_unix_ms": 1000,
                            "cache": {"stale": False, "age_ms": 9.0}, "error": "",
                            "images": images if include_images else [
                                {k: v for k, v in image.items() if k != "base64"}
                                for image in images],
                        })
    return images


def test_inline_frames_carry_every_camera_without_compositing(monkeypatch):
    """inline 就是逐帧给像素：几路相机就几帧，不做拼图（视角数量不写死）。"""
    images = _install_frames(monkeypatch, 3)
    payload = read(sections="frames", include_frames="inline")
    frames = payload["sections"]["frames"]["frames"]
    assert [frame["stream_id"] for frame in frames["images"]] == [
        "camera_0", "camera_1", "camera_2"]
    assert all(frame.get("base64") for frame in frames["images"])
    assert "sprite" not in frames, "不再合成拼图"
    assert len(frames["frames"]) == 3, "逐帧来源仍然给全"


def test_inline_frames_scale_to_any_camera_count(monkeypatch):
    """5 路相机也必须原样返回 5 帧——这是「不写死视角数量」的回归点。"""
    _install_frames(monkeypatch, 5)
    payload = read(sections="frames", include_frames="inline")
    frames = payload["sections"]["frames"]["frames"]
    assert len(frames["images"]) == 5
    assert len({frame["stream_id"] for frame in frames["images"]}) == 5


class _HistoryRing:
    """History pool fake keyed by the short camera slots used by H.264."""

    def __init__(self, cameras=("front", "left", "right")):
        self.cameras = list(cameras)
        self.requests = []

    def stats(self):
        return {"cameras": list(self.cameras)}

    def window(self, *, last_s=None, since_ms=None, until_ms=None, fps=1.0,
               cameras=None, max_frames=120):
        selected = list(cameras or self.cameras)
        self.requests.append(selected)
        return {
            "streams": selected,
            "frames": [
                {"stream_id": camera, "t_ms": 1000 + index,
                 "frame_id": f"h264-{camera}-{1000 + index}",
                 "timestamp_source": "h264_ring", "observation_id": None,
                 "byte_length": 4, "base64": "aGk="}
                for index, camera in enumerate(selected)
            ],
            "window": {}, "cached": {},
        }


def test_look_recent_and_window_filter_canonical_camera_streams(monkeypatch):
    """现场基线：look(recent,streams="camera_front") 曾回 0 条，alias 回 1 条。"""
    ring = _HistoryRing()
    monkeypatch.setattr(server, "_look_ring", lambda: ring)
    for what in ("recent", "window"):
        for requested in ("camera_front", "front"):
            payload = read(sections="frames", what=what, last_s=3,
                           since_ms=1, until_ms=2, fps=1,
                           streams=requested, include_frames="inline")
            body = payload["sections"]["frames"]
            assert [row["stream_id"] for row in body["frames"]["frames"]] == [
                "camera_front"], (what, requested, body)
            assert [row["stream_id"] for row in body["frames"]["images"]] == [
                "camera_front"], (what, requested, body)
            assert body["frames"]["frames"][0]["ref"] == (
                "attachment://frame/camera_front/h264-front-1000")
            assert "unknown_streams" not in body["status"]
    # The history pool was asked by its short slot, never the canonical name.
    assert ring.requests == [["front"], ["front"], ["front"], ["front"]]


@pytest.mark.parametrize("what", ["window", "recent", "minutes"])
def test_history_look_limits_inline_and_refs_per_camera(monkeypatch, what):
    import frame_ring

    streams = ("camera_front", "camera_left")
    end = int(time.time() * 1000)
    start = end - 300_000
    samples = iter(range(start, end + 1, 5000))
    time_range = {"until_ms": end}
    if what == "window":
        time_range["since_ms"] = start
    elif what == "recent":
        time_range["last_s"] = 300

    def capture():
        timestamp = next(samples)
        return {"images": [
            {"stream_id": stream, "timestamp_unix_ms": timestamp,
             "frame_id": f"{stream}-{timestamp}", "base64": "aGk="}
            for stream in streams
        ]}

    ring = frame_ring.FrameRing(capture, window_s=600)
    for _ in range(61):
        assert ring.capture_once()
    monkeypatch.setattr(server, "_look_ring", lambda: None)
    monkeypatch.setattr(server, "_frame_ring", lambda: ring)
    payload = read(sections="frames", what=what, fps=0.2, max_frames=3,
                   include_frames="inline", **time_range)
    frames = payload["sections"]["frames"]["frames"]
    assert frames["window"]["planned_per_stream"] == 3
    for stream in streams:
        for rows, stamp_key in ((frames["frames"], "t_ms"), (frames["images"], "timestamp_unix_ms")):
            stamps = [row[stamp_key] for row in rows if row["stream_id"] == stream]
            assert stamps == [start, start + 150_000, end]
    assert [row["ref"] for row in payload["refs"]] == [row["ref"] for row in frames["frames"]]


def test_history_budget_keeps_original_refs_without_reading_current_frame(monkeypatch):
    monkeypatch.setattr(server, "_look_ring", lambda: _HistoryRing(("front",)))
    captures = []
    monkeypatch.setattr(server, "_obs_payload", lambda **kwargs: captures.append(kwargs) or {})
    payload = read(sections="frames", what="recent", last_s=3, include_frames="inline",
                   budget_bytes=1)
    assert captures == []
    assert payload["truncated"]
    assert [item["frame_id"] for item in payload["refs"]] == ["h264-front-1000"]


def test_look_current_respects_stream_filter_for_metadata_and_pixels(monkeypatch):
    """当前帧也必须遵守 streams 过滤，而不是把三路都塞回来。"""
    images = [
        {"stream_id": stream, "frame_id": f"{stream}-1",
         "timestamp_unix_ms": 1000, "byte_length": 4, "base64": "aGk=",
         "media_type": "image/jpeg"}
        for stream in ("camera_front", "camera_left", "camera_right")
    ]
    monkeypatch.setattr(server, "_obs_payload", lambda include_images=True,
                        force_fresh=False: {
                            "observation_id": "obs-1", "captured_at_unix_ms": 1000,
                            "cache": {"stale": False}, "error": "",
                            "images": images,
                        })
    payload = read(sections="frames", streams="front", include_frames="inline")
    body = payload["sections"]["frames"]["frames"]
    assert [row["stream_id"] for row in body["frames"]] == ["camera_front"]
    assert [row["stream_id"] for row in body["images"]] == ["camera_front"]
    assert body["frames"][0]["ref"] == (
        "attachment://frame/camera_front/camera_front-1")


def test_look_unknown_stream_is_reported_not_silently_unfiltered(monkeypatch):
    ring = _HistoryRing()
    monkeypatch.setattr(server, "_look_ring", lambda: ring)
    payload = read(sections="frames", what="recent", streams="camera_back",
                   last_s=3, fps=1)
    body = payload["sections"]["frames"]
    assert body["frames"]["frames"] == []
    assert body["status"]["unknown_streams"] == ["camera_back"]


def test_include_frames_rejects_unknown_mode():
    with pytest.raises(agent_surface._SurfaceError) as excinfo:
        read(sections="overview", include_frames="huge")
    assert "include_frames" in str(excinfo.value)


def test_frames_section_is_the_lightweight_watch_surface(monkeypatch):
    """`sections="frames"` 只回帧 + 状态摘要：看现场不该顺带搬 500KB 的配置。"""
    monkeypatch.setattr(server, "_obs_payload", lambda include_images=True, force_fresh=False: {
        "observation_id": "obs-1", "captured_at_unix_ms": 1000,
        "cache": {"stale": False}, "error": "", "images": [],
    })
    payload = read(sections="frames")
    body = payload["sections"]["frames"]
    assert {"frames", "status"} <= set(body)
    assert body["what"] == "current"
    assert set(body["status"]) == {
        "busy", "paused", "human_hold", "task_id",
        "active_instruction", "active_detail", "active_execution_scheme"}


def test_include_frames_rejects_unknown_mode():
    with pytest.raises(agent_surface._SurfaceError) as excinfo:
        read(sections="overview", include_frames="huge")
    assert "include_frames" in str(excinfo.value)


def test_frames_section_is_the_lightweight_watch_surface(monkeypatch):
    """`sections="frames"` 只回帧 + 状态摘要：看现场不该顺带搬 500KB 的配置。"""
    monkeypatch.setattr(server, "_obs_payload", lambda include_images=True, force_fresh=False: {
        "observation_id": "obs-1", "captured_at_unix_ms": 1000,
        "cache": {"stale": False}, "error": "", "images": [],
    })
    payload = read(sections="frames")
    body = payload["sections"]["frames"]
    # 2026-10-26：frames 分区多了 what（current/recent/window/minutes）；current 口径仍是「帧 + 状态摘要」，不搬配置。
    assert {"frames", "status"} <= set(body)
    assert body["what"] == "current"
    assert "settings" not in body and "registries" not in body
    assert set(body["status"]) == {
        "busy", "paused", "human_hold", "task_id",
        "active_instruction", "active_detail", "active_execution_scheme"}




def test_mail_subscription_forwards_since_and_wait_s(monkeypatch):
    """Agent 的邮件订阅长轮询：`since` 与 `wait_s` 必须原样落到 /mails 查询串。

    2026-10-26 现场评估发现 wait_s 没进 ctx（只写在文档里），于是
    `platform_read(sections="mail", since=..., wait_s=25)` 立刻返回 0 行
    （waited_ms≈1），Agent 只能忙轮询——订阅通道形同虚设。
    """
    captured = {}

    def fake_mails(query):
        captured["query"] = query
        return {"ok": True, "rows": [], "count": 0, "cursor": 5,
                "waited_ms": 25000.0, "total": 0}, 200

    monkeypatch.setattr(server, "_mails_payload", fake_mails)
    payload, code = agent_surface.platform_read_payload(
        {"sections": "mail", "task_id": "run-x", "since": "5", "wait_s": 25})
    assert code == 200
    query = captured["query"]
    assert "task_id=run-x" in query
    assert "since=5" in query
    assert "wait_s=25" in query
    mail = (payload.get("sections") or {}).get("mail") or {}
    assert (mail.get("mail") or {}).get("waited_ms") == 25000.0
