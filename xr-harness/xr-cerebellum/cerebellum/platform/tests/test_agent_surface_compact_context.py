"""Contract tests for the explicit ``snapshot`` / ``run_context`` reads.

These sections are intentionally not part of ``sections="all"``: they are
small, bounded projections for Agent context, built from the same existing
helpers as the large read surface.  The fake server below keeps the tests
honest about which probes are actually called (no task sweep for a by-id read,
no frame capture for ``include_frames=none``).
"""
from __future__ import annotations

import json
import pathlib
import sys
from types import SimpleNamespace

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
sys.path.insert(0, str(PLATFORM))

from domains import agent_surface  # noqa: E402


def read(**params):
    payload, code = agent_surface.platform_read_payload(params)
    assert code == 200
    return payload


def _snapshot(*, busy=False, paused=False, human_hold=False, task_id=None,
              takeover=None):
    return {
        "ok": True,
        "busy": busy,
        "paused": paused,
        "human_hold": human_hold,
        "run_slot_busy": busy,
        "active_task_id": task_id,
        "active_instruction": "整理桌面" if task_id else None,
        "active_task": "整理桌面" if task_id else None,
        "active_detail": "把杯子放到左边" if task_id else None,
        "takeover": takeover,
    }


def _fake_host(monkeypatch, *, snap=None, system0=None, health=None, rap=None,
               obs=None, discovery_error=None, replay_busy=False,
               replay_error=None, ownership=None):
    host = SimpleNamespace()
    host._snapshot = lambda: dict(snap or _snapshot())
    if system0 is None:
        system0 = {
            "ok": True,
            "selected": "sim",
            "execution": "sim",
            "motion_addr": "127.0.0.1:19600",
            "selected_profile": {
                "connection": {"configured": True},
                "discovery_error": discovery_error,
            },
            "machine": {"ok": True, "id": "sim", "label": "Sim", "capabilities": []},
            "scene_runtime": {"scene_state": "ready", "selected_scene": "default"},
            "camera_streams": [
                {"id": "camera_front", "stream_id": "camera_front", "label": "前视",
                 "role": "head", "whep_url": "http://internal/live/1/whep"},
                {"id": "camera_left", "stream_id": "camera_left", "label": "左臂",
                 "role": "left_wrist", "whep_url": "http://internal/live/2/whep"},
            ],
        }
    host._system0_snapshot = lambda: dict(system0)
    if ownership is None:
        ownership = {'owner': None, 'request_id': None, 'reservation': None,
                     'holder': None, 'stopping': False, 'blocked': '',
                     'transferring': False, 'reservation_revoked': False}
    host._command_service = SimpleNamespace(gateway=SimpleNamespace(
        snapshot=lambda address: dict(ownership)))
    host.motion_client = SimpleNamespace(stub_raw=lambda address: SimpleNamespace(
        env_read=lambda method, timeout=3: {}))
    def replay_is_busy():
        if replay_error is not None:
            raise replay_error
        return replay_busy

    monkeypatch.setitem(sys.modules, "trajectory_replay",
                        SimpleNamespace(is_busy=replay_is_busy))
    if health is None:
        health = lambda selected: {"health": lambda: {
            "healthy": True, "robot_ready": True, "busy": False,
            "version": "1.0", "backend": "sim", "error": ""}}
    host._system0_deps = health
    host._rap_snapshot_payload = lambda summary=True: dict(rap or {
        "ok": True,
        "generated_at_unix_ms": 1234,
        "registry": {"enabled": False, "dynamic_tool_limit": 8},
        "runtimes": [
            {"id": "sim", "connected": True, "delivered": False, "error": ""},
        ],
    })
    host._obs_payload = obs or (lambda include_images=True, force_fresh=False: {
        "observation_id": "obs-1",
        "captured_at_unix_ms": 1000,
        "cache": {"stale": False, "age_ms": 4.0},
        "error": "",
        "images": [
            {"stream_id": "camera_front", "frame_id": "f-front",
             "timestamp_unix_ms": 1010, "byte_length": 100},
            {"stream_id": "camera_left", "frame_id": "f-left",
             "timestamp_unix_ms": 1011, "byte_length": 100},
        ],
    })
    monkeypatch.setitem(sys.modules, "server", host)
    return host


def _fake_run_host(monkeypatch, tmp_path, *, active=None, ids=None, plan=None,
                   runtime=None):
    runs = tmp_path / "runs"
    recordings = tmp_path / "recordings"
    runs.mkdir()
    recordings.mkdir()
    host = SimpleNamespace()
    host.RUNS_ROOT = str(runs)
    host.RECORDINGS_ROOT = str(recordings)
    host._snapshot = lambda: _snapshot(
        busy=bool(active), task_id=active,
        takeover=({"phase": "active", "session_id": "s-1", "awaiting_reason": False}
                  if active else None))
    host._valid_task_id = lambda task_id: bool(task_id) and task_id == str(task_id) \
        and "/" not in task_id and "\\" not in task_id and ".." not in task_id
    host._run_dir = lambda task_id: str(runs / task_id)
    host._run_file = lambda task_id, name: str(runs / task_id / name)
    host._recording_dir = lambda task_id: str(recordings / task_id)
    host._tasks_payload = lambda query="": {"ids": list(ids or [])}
    host._plan_get_payload = lambda task_id: (plan or {
        "ok": True, "task_id": task_id, "running": True, "revision": 3,
        "active": "step-1", "total": 2,
        "active_instruction": "拿起杯子",
        "current_instruction": "拿起杯子", "current_mode": "plan",
        "plan": {"active": "step-1", "steps": [
            {"id": "step-1", "goal_id": "g1", "status": "running",
             "instruction": "拿起杯子"},
            {"id": "step-2", "goal_id": "g2", "status": "pending",
             "instruction": "放到左边"},
        ]},
    }, 200)
    host._runtime_snapshot_payload = lambda task_id: runtime or {
        "run_id": task_id, "revision": 7, "authority": "ai",
        "authority_epoch": 2, "phase": "running", "watcher_state": "watching",
        "current_step": 1, "total_steps": 2, "event_seq": 9,
        "pending_confirmation": False, "pending_correction": False,
        "last_source": "watcher", "last_reason": "step advanced",
        "mistake_confirm_count": 0, "mistake_confirm_required": 1,
        "correction_cycles": 0, "correction_budget": 3,
    }
    monkeypatch.setitem(sys.modules, "server", host)
    return host, runs, recordings


def _seed_run(runs: pathlib.Path, recordings: pathlib.Path, task_id: str,
              *, secret: bool = False, **overrides):
    run_dir = runs / task_id
    run_dir.mkdir(parents=True)
    meta = {
        "task_id": task_id,
        "status": "finished",
        "instruction": "整理桌面",
        "task": "整理桌面",
        "detail": "把杯子放到左边",
        "started_at": 100.0,
        "ended_at": 112.0,
        "duration_s": 12.0,
        "loop_rc": 0,
        "watcher_rc": 0,
        "verdict": "complete",
        "run_mode": "joint",
        "watcher_type": "vlm",
        "watcher_scheme": "link",
        "source": "operator",
        "runtime_revision": 7,
    }
    if secret:
        meta.update({
            "vla_uri": "secret://token-value",
            "runtime_file": "/tmp/internal/runtime.json",
            "error": f"{run_dir}/vla.log failed",
            "vla_backend_def": {"api_key": "super-secret"},
        })
    meta.update(overrides)
    (run_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
    if secret:
        (run_dir / "vla.log").write_text("RAW LOG SECRET\n", encoding="utf-8")
    package = recordings / task_id
    package.mkdir(parents=True)
    (package / "manifest.json").write_text(json.dumps({
        "schema_version": 1,
        "task_id": task_id,
        "status": "ready",
        "duration_s": 12.0,
        "record_video": True,
        "replay": {"samples": 120},
        "videos": {"camera_front": "front.mp4", "camera_left": "left.mp4"},
        "errors": [],
        "package_bytes": 2048,
    }), encoding="utf-8")
    return run_dir


def test_explicit_sections_are_accepted_but_not_in_all(monkeypatch, tmp_path):
    _fake_run_host(monkeypatch, tmp_path)
    payload = read(sections="all")
    assert "snapshot" not in payload["sections"]
    assert "run_context" not in payload["sections"]
    payload = read(sections="snapshot,run_context")
    assert list(payload["sections"]) == ["snapshot", "run_context"]


def test_snapshot_is_small_idle_read_with_cameras_and_readiness(monkeypatch):
    _fake_host(monkeypatch)
    payload = read(sections="snapshot")
    body = payload["sections"]["snapshot"]
    assert body["status"]["state"] == "idle"
    assert body["status"]["task_id"] is None
    assert body["system0"]["selected"] == "sim"
    assert body["system0"]["connected"] is True
    assert body["rap"]["selected_runtime"]["id"] == "sim"
    assert body["motion"]["state"] == "ready"
    assert body["motion"]["ready"] is True
    assert body["motion"]["ownership"]["available"] is True
    cameras = body["cameras"]
    assert [item["stream_id"] for item in cameras["items"]] == [
        "camera_front", "camera_left"]
    front = cameras["items"][0]
    assert front["latest"]["frame_id"] == "f-front"
    assert front["latest"]["timestamp_unix_ms"] == 1010
    assert front["latest"]["ref"] == "attachment://frame/camera_front/f-front"
    # URLs from System0 descriptors are not part of the compact read.
    assert "whep_url" not in json.dumps(body)
    assert cameras['native_media']['available'] is False


def test_snapshot_exposes_per_camera_media_failures_not_only_system0_health(monkeypatch):
    host = _fake_host(monkeypatch)
    environment = {
        'runtime_id': 'sim-native',
        'capture_diagnostics': {'sequence': 19},
        'media_diagnostics': {'cameras': {
            'camera.wrist1': {
                'state': 'api_unavailable', 'ready': False,
                'api_ready': False, 'api_video_ready': False,
                'encoder_running': True, 'barrier': False,
                'last_error': 'encoder write failed: TimeoutError',
                'encoder_stderr_tail': '[mjpeg] overread 8',
                'generation': 'generation-19', 'dropped_count': 31,
                'last_stop_reason': 'encoder write failed: TimeoutError',
                'stop_count': 31,
            },
        }},
    }
    class Transport:
        def env_read(self, method, timeout=3):
            assert method == 'Describe'
            return environment

    host.motion_client = SimpleNamespace(stub_raw=lambda address: Transport())
    body = read(sections='snapshot')['sections']['snapshot']
    media = body['cameras']['native_media']
    wrist = media['cameras']['camera.wrist1']
    assert media['available'] is True and media['runtime_id'] == 'sim-native'
    assert media['capture']['sequence'] == 19
    assert wrist['ready'] is False and wrist['api_ready'] is False
    assert wrist['encoder_running'] is True
    assert wrist['last_error'] == 'encoder write failed: TimeoutError'
    assert wrist['encoder_stderr_tail'] == '[mjpeg] overread 8'
    assert wrist['last_stop_reason'] == 'encoder write failed: TimeoutError'
    assert wrist['stop_count'] == 31
    assert body['status']['state'] == 'idle'


def test_snapshot_idle_platform_does_not_hide_execution_reservation(monkeypatch):
    _fake_host(monkeypatch, ownership={
        'owner': None, 'request_id': None, 'stopping': False, 'blocked': '',
        'reservation': 'old-owner', 'holder': 'old-holder',
        'transferring': False, 'reservation_revoked': False})
    body = read(sections='snapshot')['sections']['snapshot']
    assert body['status']['state'] == 'idle'
    assert body['motion']['state'] == 'blocked'
    assert body['motion']['ready'] is False
    reason = next(row for row in body['motion']['reasons']
                  if row['code'] == 'control_reserved')
    assert 'old-owner' in reason['detail'] and 'old-holder' in reason['detail']


def test_snapshot_active_pause_and_takeover_state(monkeypatch):
    snap = _snapshot(
        busy=True, paused=True, human_hold=True, task_id="run-1",
        takeover={"phase": "active", "session_id": "s-1", "awaiting_reason": False})
    _fake_host(monkeypatch, snap=snap, health=lambda selected: {"health": lambda: {
        "healthy": True, "robot_ready": True, "busy": True, "error": ""}})
    body = read(sections="snapshot")["sections"]["snapshot"]
    assert body["status"]["state"] == "takeover"
    assert body["status"]["busy"] and body["status"]["paused"]
    assert body["status"]["human_hold"]
    assert body["status"]["takeover"]["phase"] == "active"
    assert body["motion"]["state"] == "blocked"
    assert {reason["code"] for reason in body["motion"]["reasons"]} >= {
        "system0_busy", "takeover_active"}


@pytest.mark.parametrize(("blocker", "code"), [
    ({"run_slot_busy": True}, "run_slot_busy"),
    ({"zeroing": {"active": True}}, "zeroing_active"),
    ({"teleop": {"active": True}}, "teleop_active"),
])
def test_snapshot_readiness_includes_explicit_slot_zeroing_and_teleop_blockers(
        monkeypatch, blocker, code):
    snap = _snapshot()
    snap.update(blocker)
    _fake_host(monkeypatch, snap=snap)
    body = read(sections="snapshot")["sections"]["snapshot"]
    assert body["motion"]["state"] == "blocked"
    assert body["motion"]["ready"] is False
    assert code in {reason["code"] for reason in body["motion"]["reasons"]}


def test_snapshot_discovery_error_blocks_ready_health_with_redacted_reason(monkeypatch):
    _fake_host(
        monkeypatch,
        discovery_error="discovery failed at /tmp/internal/adapter.sock "
                        "via grpc://10.0.0.7:50051")
    body = read(sections="snapshot")["sections"]["snapshot"]
    assert body["status"]["state"] == "idle"
    assert body["system0"]["health"]["state"] == "healthy"
    motion = body["motion"]
    assert motion["state"] == "blocked"
    assert motion["ready"] is False
    reason = next(item for item in motion["reasons"]
                  if item["code"] == "system0_discovery_unavailable")
    assert "<path>" in reason["detail"]
    assert "<uri>" in reason["detail"]
    assert "/tmp/internal" not in reason["detail"]
    assert "10.0.0.7" not in reason["detail"]


def test_snapshot_trajectory_replay_busy_blocks_ready_health(monkeypatch):
    _fake_host(monkeypatch, replay_busy=True)
    body = read(sections="snapshot")["sections"]["snapshot"]
    assert body["system0"]["health"]["state"] == "healthy"
    motion = body["motion"]
    assert motion["state"] == "blocked"
    assert motion["ready"] is False
    assert "trajectory_replay_busy" in {
        reason["code"] for reason in motion["reasons"]}


def test_snapshot_trajectory_replay_probe_failure_is_unknown_not_ready(monkeypatch):
    _fake_host(monkeypatch, replay_error=RuntimeError(
        "replay state at /tmp/internal/replay.sock unavailable"))
    body = read(sections="snapshot")["sections"]["snapshot"]
    motion = body["motion"]
    assert motion["state"] == "unknown"
    assert motion["ready"] is None
    reason = next(item for item in motion["reasons"]
                  if item["code"] == "trajectory_replay_unknown")
    assert "<path>" in reason["detail"]
    assert "/tmp/internal" not in reason["detail"]


def test_snapshot_disconnected_probe_is_unknown_not_ready(monkeypatch):
    def unavailable(selected):
        raise RuntimeError("adapter offline")

    _fake_host(monkeypatch, health=unavailable, rap={
        "ok": True, "registry": {}, "runtimes": []})
    body = read(sections="snapshot")["sections"]["snapshot"]
    assert body["system0"]["connected"] is False
    assert body["system0"]["health"]["state"] == "unknown"
    assert body["motion"]["state"] == "unknown"
    assert body["motion"]["ready"] is None
    assert body["motion"]["reasons"][0]["code"] == "system0_health_unavailable"
    assert body["rap"]["state"] == "unknown"
    assert "not cached" in body["rap"]["reason"]


def test_snapshot_cold_rap_catalog_is_not_machine_connection_evidence(monkeypatch):
    """冷缓存只说明能力目录没拉过，不说明实机连接（实机证据是 system0.health）。

    真实会话回归（2026-11-09）：rap.state=unknown 被读成「实机连接未知」，
    而 live system0.health 与三路帧都正常；且 reason 曾推着只读任务去补调
    rap(op="profiles")。字段值保持兼容（state 仍是 unknown）。
    """
    _fake_host(monkeypatch, rap={"ok": True, "registry": {}, "runtimes": []})
    body = read(sections="snapshot")["sections"]["snapshot"]
    rap = body["rap"]
    assert rap["state"] == "unknown"
    assert rap["selected_runtime"] is None
    assert rap["catalog_cached"] is False
    assert "not cached" in rap["reason"]
    # 冷缓存与实机连接是两类证据：live 机器证据在同屏 system0.health。
    assert "machine connection" in rap["reason"]
    assert "system0.health" in rap["reason"]
    # 只读 compact observe 不被推着补调用。
    assert "rap(op=" not in json.dumps(rap, ensure_ascii=False)
    # 而实机连接的 live 证据确实健康（与本用例的 health 探针一致）。
    assert body["system0"]["health"]["state"] == "healthy"
    assert body["system0"]["connected"] is True


def test_snapshot_cached_rap_catalog_still_distinguishes_evidence(monkeypatch):
    """目录已缓存但选中 runtime 不在其中：仍是目录证据，字段不变、不补调用。"""
    _fake_host(monkeypatch, rap={
        "ok": True, "registry": {}, "runtimes": [
            {"id": "other", "connected": True, "delivered": False, "error": ""}]})
    rap = read(sections="snapshot")["sections"]["snapshot"]["rap"]
    assert rap["state"] == "unknown"
    assert rap["catalog_cached"] is True
    assert "not present in the cached RAP catalog" in rap["reason"]
    assert "rap(op=" not in json.dumps(rap, ensure_ascii=False)


def test_snapshot_inline_degrades_to_refs_without_pixels(monkeypatch):
    calls = []

    def obs(include_images=True, force_fresh=False):
        calls.append(bool(include_images))
        return {
            "observation_id": "obs-1", "captured_at_unix_ms": 1000,
            "cache": {"stale": False, "age_ms": 4.0}, "error": "",
            "images": [
                {"stream_id": "camera_front", "frame_id": "f-front",
                 "timestamp_unix_ms": 1010, "byte_length": 100, "base64": "aGk="},
            ],
        }

    _fake_host(monkeypatch, obs=obs)
    body = read(sections="snapshot", include_frames="inline")["sections"]["snapshot"]
    assert calls == [False], "snapshot never asks the observation cache for pixels"
    assert body["bounds"]["frames"] == "refs"
    assert body["cameras"]["observation"]["included"] is True


def test_wire_snapshot_inline_and_aggregate_share_current_sample(monkeypatch):
    import mcp_wire

    host = _fake_host(monkeypatch)
    sample = host._obs_payload
    state_calls, frame_calls = [], []
    host._tasks_payload = lambda: {"ids": []}

    def changing_state():
        state_calls.append(1)
        return _snapshot(busy=len(state_calls) % 2 == 1)

    def changing_frames(include_images):
        frame_calls.append(include_images)
        payload = sample(include_images=include_images)
        for image in payload["images"]:
            image.update(frame_id=f"{image['stream_id']}-{len(frame_calls)}", base64="aGk=")
        return payload

    host._snapshot = changing_state
    host._obs_payload = changing_frames
    for call, args in enumerate([
        {"op": "snapshot", "params": {"include_frames": "inline"}},
        {"op": "read", "params": {"sections": "snapshot,run_context,frames",
                                  "include_frames": "inline"}},
    ], start=1):
        tool, params = mcp_wire.route("platform", args)
        assert tool == "platform_read"
        sections = read(**params)["sections"]
        assert len(state_calls) == call
        assert frame_calls == [True] * call
        assert sections["snapshot"]["status"]["busy"] == sections["frames"]["status"]["busy"]
        refs = [camera["latest"]["frame_id"] for camera in sections["snapshot"]["cameras"]["items"]]
        images = sections["frames"]["frames"]["images"]
        assert refs == [image["frame_id"] for image in images]
        assert all(image["base64"] for image in images)
        if args["op"] == "read":
            assert sections["run_context"]["found"] is False


def test_read_failure_identifies_sections_and_keeps_successful_results(monkeypatch):
    _fake_host(monkeypatch, snap=_snapshot(task_id="active-now"))

    def unavailable(name, ctx):
        raise RuntimeError("fixture offline")

    monkeypatch.setitem(agent_surface._SECTION_HANDLERS, "run_context", unavailable)
    for names in ("run_context", "run_context,frames"):
        result = read(sections=names, task_id="past-run")
        assert result["ok"] and result["partial"] and result["failed_sections"] == ["run_context"]
        assert "fixture offline" in result["sections"]["run_context"]["error"]
        if "frames" in result["sections"]:
            assert result["sections"]["frames"]["status"]["task_id"] == "active-now"


def test_oversized_inline_sample_keeps_its_original_refs(monkeypatch):
    host = _fake_host(monkeypatch)
    sample = host._obs_payload
    calls = []

    def oversized(include_images):
        calls.append(include_images)
        payload = sample()
        payload["observation_id"] = f"sample-{len(calls)}"
        return payload

    host._obs_payload = oversized
    monkeypatch.setattr(agent_surface, "INLINE_BUDGET_BYTES", 1)
    frames = read(sections="frames", include_frames="inline")["sections"]["frames"]["frames"]
    assert calls == [True]
    assert frames["observation_id"] == "sample-1"
    assert frames["degraded"] and frames["images"] is None
    assert len(frames["frames"]) == 2


def test_snapshot_include_frames_none_skips_observation(monkeypatch):
    def should_not_run(include_images=True, force_fresh=False):
        raise AssertionError("include_frames=none must not capture frames")

    _fake_host(monkeypatch, obs=should_not_run)
    body = read(sections="snapshot", include_frames="none")["sections"]["snapshot"]
    assert body["cameras"]["observation"] == {
        "included": False, "reason": "include_frames=none"}
    assert [item["stream_id"] for item in body["cameras"]["items"]] == [
        "camera_front", "camera_left"]
    assert all("latest" not in item for item in body["cameras"]["items"])


def test_run_context_by_id_is_compact_and_does_not_fall_back(monkeypatch, tmp_path):
    host, runs, recordings = _fake_run_host(
        monkeypatch, tmp_path, active="run-active", ids=["run-latest"])
    _seed_run(runs, recordings, "run-1", secret=True,
              memory_scope="shared-work", long_memory_bridge=True)

    def no_task_sweep(query=""):
        raise AssertionError("a by-id read must not scan the task history")

    host._tasks_payload = no_task_sweep
    body = read(sections="run_context", task_id="run-1")["sections"]["run_context"]
    assert body["found"] is True
    assert body["task_id"] == "run-1"
    assert body["memory_scope"] == "shared-work"
    assert body["long_memory_bridge"] is True
    assert body["source"] == "requested"
    assert body["active"] is False
    assert body["state"]["instruction"] == "整理桌面"
    assert body["result"]["verdict"] == "complete"
    assert body["issues"]["latest_failure"].endswith(" failed")
    assert "<path>" in body["issues"]["latest_failure"]
    assert body["plan"]["revision"] == 3
    assert body["plan"]["steps"][0]["instruction"] == "拿起杯子"
    assert body["hot"]["snapshot"]["revision"] == 7
    assert body["recording"]["status"] == "ready"
    assert body["recording"]["playable"] is True
    assert body["recording"]["refs"]["manifest"] == "rec:run-1/manifest"
    assert body["recording"]["refs"]["download"] == "rec:run-1/download"
    assert body["recording"]["refs"]["manifest_url"] == "/recordings/run-1/manifest"
    assert body["recording"]["refs"]["download_url"] == "/recordings/run-1/download"
    text = json.dumps(body, ensure_ascii=False)
    assert "/tmp/internal" not in text
    assert "secret://token-value" not in text
    assert "super-secret" not in text
    assert "RAW LOG SECRET" not in text
    assert str(tmp_path) not in text


def test_run_context_recording_error_is_not_playable_even_with_videos(monkeypatch, tmp_path):
    _host, runs, recordings = _fake_run_host(
        monkeypatch, tmp_path, active=None, ids=["run-error"])
    _seed_run(runs, recordings, "run-error")
    manifest_path = recordings / "run-error" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.update({
        "status": "error",
        "videos": {"front": "front.mp4", "left": "left.mp4"},
        "errors": ["finalize worker unavailable; inline fallback (worker rc=-5)"],
    })
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    body = read(sections="run_context")["sections"]["run_context"]
    recording = body["recording"]
    assert recording["available"] is True
    assert recording["status"] == "error"
    assert recording["videos"] == ["front", "left"]
    assert recording["playable"] is False
    assert "error" in recording["playable_reason"]
    assert recording["refs"]["manifest"] == "rec:run-error/manifest"


@pytest.mark.parametrize(("loop_rc", "expected"), [
    (0, "finished"),
    (2, "failed"),
])
def test_run_context_derives_missing_terminal_status_from_end_and_loop_rc(
        monkeypatch, tmp_path, loop_rc, expected):
    _host, runs, recordings = _fake_run_host(
        monkeypatch, tmp_path, active=None, ids=["run-legacy"])
    _seed_run(runs, recordings, "run-legacy", status=None, loop_rc=loop_rc)
    body = read(sections="run_context")["sections"]["run_context"]
    assert body["state"]["status"] == expected
    assert body["state"]["status_derived"] is True
    assert body["result"]["status"] == expected
    assert body["result"]["verdict"] == "complete"


def test_run_context_prefers_active_run_without_history_scan(monkeypatch, tmp_path):
    host, runs, recordings = _fake_run_host(
        monkeypatch, tmp_path, active="run-active", ids=["run-latest"])
    _seed_run(runs, recordings, "run-active")

    def no_task_sweep(query=""):
        raise AssertionError("the active run must not trigger a history scan")

    host._tasks_payload = no_task_sweep
    body = read(sections="run_context")["sections"]["run_context"]
    assert body["found"] is True
    assert body["task_id"] == "run-active"
    assert body["source"] == "active"
    assert body["active"] is True


def test_run_context_falls_back_to_latest_real_run(monkeypatch, tmp_path):
    host, runs, recordings = _fake_run_host(
        monkeypatch, tmp_path, active=None, ids=["run-latest"])
    _seed_run(runs, recordings, "run-latest")
    body = read(sections="run_context")["sections"]["run_context"]
    assert body["found"] is True
    assert body["task_id"] == "run-latest"
    assert body["source"] == "latest"
    assert body["active"] is False


def test_run_context_missing_id_never_mixes_active_or_latest(monkeypatch, tmp_path):
    host, _runs, _recordings = _fake_run_host(
        monkeypatch, tmp_path, active="run-active", ids=["run-latest"])

    def no_task_sweep(query=""):
        raise AssertionError("missing requested id must not fall back")

    host._tasks_payload = no_task_sweep
    body = read(sections="run_context", task_id="run-missing")["sections"]["run_context"]
    assert body["found"] is False
    assert body["requested_task_id"] == "run-missing"
    assert body["task_id"] is None
    assert body["source"] == "requested"
    assert "not found" in body["reason"]
    assert body["warnings"]


def test_run_context_reports_empty_idle_state(monkeypatch, tmp_path):
    _fake_run_host(monkeypatch, tmp_path, active=None, ids=[])
    body = read(sections="run_context")["sections"]["run_context"]
    assert body["found"] is False
    assert body["task_id"] is None
    assert body["reason"] == "no active or recorded run"
