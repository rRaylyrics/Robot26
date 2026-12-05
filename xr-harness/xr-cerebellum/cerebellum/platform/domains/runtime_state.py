#!/usr/bin/env python3
"""运行态读写域（2026-09 从 server.py 平移）：

* 登记表：_runtime_registry（进程内 <task_id> → RuntimeOverrides 文档）+ 读写锁 + 路径
* 落盘与事件：_runtime_persist（原子写）、_runtime_event_sink（统一事件流的运行态出口）、
  _runtime_for_task（按需创建/读取一 run 的运行态）
* 读口：/runtime、/api/v1/runs/<id>/state 用的快照/事件/计时/公开态四个 payload
* 载荷：_runtime_initial_payload（run 起点的默认运行态）与 _runtime_edit_payload（改签）

函数体逐行未改；凡是要读 server 的模块级状态/工具（_active / _state_lock / _RuntimeCoordinator /
_snapshot / _watcher_schemes_payload …）一律经 _srv() 延迟取——server 会 import 本模块，
模块级反向依赖会成环；延迟取同时保住补丁语义。登记表只被本域读写，随域一起搬（铁律 3）。"""

import copy
import json
import os
import re
import threading
import time
from urllib.parse import parse_qs

import data_sources.json_store as json_store
import perf_timeline
import run_events
import runtime_overrides

__all__ = [
    '_runtime_registry_lock',
    '_runtime_registry',
    '_runtime_live',
    '_runtime_mark_live',
    '_runtime_mark_inactive',
    '_runtime_is_live',
    '_runtime_paths',
    '_runtime_event_sink',
    '_runtime_persist',
    '_runtime_for_task',
    '_runtime_snapshot_payload',
    '_runtime_events_payload',
    '_events_payload',
    '_runtime_timings_payload',
    '_runtime_task_context',
    '_runtime_public',
    '_runtime_get_payload',
    '_runtime_initial_payload',
    '_runtime_edit_payload',
]


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


_runtime_registry_lock = threading.RLock()
_runtime_registry = {}
#: Run ids whose coordinator was created by *this* process.  A persisted
#: runtime.json can survive a crash/restart, but a run-scoped credential must
#: not be allowed to rewrite that history after the process that owned it is
#: gone.  This set is deliberately process-local (never persisted).
_runtime_live: set[str] = set()


def _runtime_mark_live(task_id):
    task_id = str(task_id or "").strip()
    if task_id:
        with _runtime_registry_lock:
            _runtime_live.add(task_id)


def _runtime_mark_inactive(task_id):
    task_id = str(task_id or "").strip()
    if task_id:
        with _runtime_registry_lock:
            _runtime_live.discard(task_id)


def _runtime_is_live(task_id):
    task_id = str(task_id or "").strip()
    if not task_id:
        return False
    with _runtime_registry_lock:
        return task_id in _runtime_live


def _runtime_paths(task_id):
    return _srv()._run_file(task_id, "runtime.json"), _srv()._run_file(task_id, "runtime-events.jsonl")


def _runtime_event_sink(task_id, event):
    """Append one immutable coordinator event; never raise into a control call."""
    try:
        _, events_path = _runtime_paths(task_id)
        os.makedirs(os.path.dirname(events_path), exist_ok=True)
        with open(events_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event.as_dict(), ensure_ascii=False,
                                    separators=(",", ":")) + "\n")
            handle.flush()
        # Keep a separate monotonic trace so post-run reports can quantify the
        # exact reducer/event gaps without parsing human-oriented logs.
        perf_timeline.record(
            "runtime.event", run_id=task_id,
            event_seq=event.event_seq, event_kind=event.kind,
            source=event.source, revision=event.revision,
            authority_epoch=event.authority_epoch,
            step=event.step, execution_id=event.execution_id,
            accepted=event.accepted,
            event_monotonic_ns=getattr(event, "monotonic_ns", None),
        )
    except (OSError, TypeError, ValueError):
        print(f"[runtime] failed to persist event for {task_id}", flush=True)


def _runtime_persist(task_id, runtime):
    try:
        state_path, _ = _runtime_paths(task_id)
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        _srv()._write_json(state_path, runtime.document())
    except (OSError, TypeError, ValueError):
        print(f"[runtime] failed to persist snapshot for {task_id}", flush=True)


def _runtime_for_task(task_id, *, total_steps=None, takeover_on_error=False,
                     mistake_confirm_n=1, correction_budget=3, create=True):
    """Return the canonical coordinator for a run, restoring its snapshot when possible."""
    task_id = str(task_id or "").strip()
    if not task_id:
        return None
    # Resolve through the host module so embedders and tests can replace the
    # registry as one unit.  Importing these names into ``server`` must not
    # leave this domain writing to a stale dictionary after such a reset.
    registry_lock = _srv()._runtime_registry_lock
    registry = _srv()._runtime_registry
    with registry_lock:
        runtime = registry.get(task_id)
        if runtime is not None:
            return runtime
        state_path, _ = _runtime_paths(task_id)
        document = json_store.read_dict(state_path)
        created_here = False
        try:
            if document:
                runtime = _srv()._RuntimeCoordinator.from_document(
                    document, event_sink=lambda event: _runtime_event_sink(task_id, event))
            elif create:
                steps = max(1, int(total_steps or 1))
                runtime = _srv()._RuntimeCoordinator(
                    task_id, total_steps=steps,
                    takeover_on_error=bool(takeover_on_error),
                    mistake_confirm_n=max(1, int(mistake_confirm_n or 1)),
                    correction_budget=max(1, int(correction_budget or 3)),
                    event_sink=lambda event: _runtime_event_sink(task_id, event))
                created_here = True
            else:
                return None
        except (TypeError, ValueError):
            if not create:
                return None
            runtime = _srv()._RuntimeCoordinator(
                task_id, total_steps=max(1, int(total_steps or 1)),
                takeover_on_error=bool(takeover_on_error),
                mistake_confirm_n=max(1, int(mistake_confirm_n or 1)),
                correction_budget=max(1, int(correction_budget or 3)),
                event_sink=lambda event: _runtime_event_sink(task_id, event))
            created_here = True
        # Recovery guard: older runs could finish their legacy thread and
        # write run.json without a coordinator terminal event.  Reconcile that
        # durable fact at first read so historical API/UI snapshots never stay
        # falsely ``phase=running`` after a restart.  This is a persistence
        # repair only; do not project a stop sentinel for an already-inactive
        # historical run.
        try:
            meta = json_store.read_dict(_srv()._run_file(task_id, "run.json")) or {}
            restored = runtime.snapshot()
            if (str(meta.get("status") or "").lower() == "finished"
                    and restored.phase not in ("stopped", "terminated")):
                runtime.stop(
                    source=restored.authority,
                    reason=("platform_restart_interrupted" if meta.get("interrupted")
                            else "recovered_finished_metadata"),
                    authority_epoch=restored.authority_epoch,
                )
                _runtime_persist(task_id, runtime)
        except (OSError, TypeError, ValueError, PermissionError, RuntimeError):
            pass
        registry[task_id] = runtime
        if created_here:
            _runtime_live.add(task_id)
        _runtime_persist(task_id, runtime)
        return runtime


def _runtime_snapshot_payload(task_id):
    runtime = _runtime_for_task(task_id, create=False)
    if runtime is None:
        return None
    return runtime.snapshot().as_dict()


def _runtime_events_payload(task_id, *, limit=500):
    """Read the append-only coordinator journal, including after restart."""
    task_id = str(task_id or "").strip()
    if not task_id:
        return {"ok": False, "error": "run_id is required"}, 400
    try:
        _, events_path = _runtime_paths(task_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid run_id"}, 400
    try:
        limit = max(1, min(int(limit or 500), 5000))
    except (TypeError, ValueError):
        limit = 500
    try:
        with open(events_path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return {"ok": True, "run_id": task_id, "events": []}, 200
    events = []
    for line in lines[-limit:]:
        try:
            item = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(item, dict):
            events.append(item)
    return {"ok": True, "run_id": task_id, "events": events}, 200


def _events_payload(query):
    """GET /events —— 本 run 的统一系统事件流（判定 / 动作 / 监视 / 接管 / 权威 /
    邮件 / 人工输入 一条时间轴）。归并与归一化在 run_events；这里只做 query 解析。
    task_id 缺省 = 当前活动 run（控制台/回放都按「正在看的这个 run」取）。"""
    params = parse_qs(query or "")
    task_id = str((params.get("task_id", [""])[0] or "")).strip()
    if not task_id:
        task_id = str(_srv()._snapshot().get("active_task_id") or "")
    raw_sources = str((params.get("sources", [""])[0] or "")).strip()
    sources = [part.strip() for part in raw_sources.split(",") if part.strip()]
    try:
        limit = int(float(params.get("limit", ["600"])[0]))
    except (TypeError, ValueError, IndexError):
        limit = 600
    limit = max(1, min(limit, 4000))
    since = None
    if params.get("since"):
        try:
            since = float(params.get("since")[0])
        except (TypeError, ValueError):
            since = None
    return run_events.collect_events(task_id, limit=limit,
                                     sources=sources or None, since=since)


def _runtime_timings_payload(task_id, *, limit=2000):
    """Return the persisted per-run timing trace for profiling and UI audits."""
    task_id = str(task_id or "").strip()
    if not task_id or not _srv()._valid_task_id(task_id):
        return {"ok": False, "error": "invalid run_id"}, 400
    try:
        limit = max(1, min(int(limit or 2000), 10000))
    except (TypeError, ValueError):
        limit = 2000
    path = _srv()._run_file(task_id, "timing.jsonl")
    rows = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle.readlines()[-limit:]:
                try:
                    item = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if isinstance(item, dict):
                    rows.append(item)
    except OSError:
        pass
    return {"ok": True, "run_id": task_id, "timings": rows}, 200


# 【卡顿修复(2026-08 审计)】plan.json 是 /state 快照面的热读：WebUI 忙时
# 100ms 轮询，每轮 _plan_snapshot 都把整份 plan.json 从盘上读出并解析一遍。
# 照 vla_registry._VLA_BACKENDS_CACHE 的 mtime+size 键控缓存模板缓存 load() 结果——plan 的
# 写入方（plan.rewrite）是 tmp 文件 + os.replace 的原子替换单写者，mtime/size
# 不变即内容不变，检查键即可安全复用；advance/correction 落盘必然换键失效。
# 缓存的是 load 出的 plan 字典，快照字段（active/total/steps…）仍每轮现算——
# 派生很便宜，贵的只是读盘+JSON 解析。单键即可：同一时刻只有一个活跃 plan，
# 换 plan 文件即换键。


# ---------------------------------------------------------------------------
# Runtime model/judge overrides (task-id addressed)
# ---------------------------------------------------------------------------
def _runtime_task_context(task_id=None, *, require_active=False):
    """Resolve the run-local runtime override file for a task."""
    requested = str(task_id or "").strip()
    with _srv()._state_lock:
        active_id = str(_srv()._active.get("task_id") or "").strip()
        active_file = _srv()._active.get("runtime_file") if active_id else None
        active = bool(_srv()._active.get("instruction") is not None and active_id)
    if not requested:
        requested = active_id
    if not requested:
        return None, None, False, {"ok": False, "error": "no active task"}, 409
    if not _srv()._valid_task_id(requested):
        return None, requested, False, {"ok": False, "error": "invalid task_id"}, 400
    running = bool(active and requested == active_id)
    path = active_file if running and active_file else _srv()._run_file(requested, "runtime_overrides.json")
    if require_active and not running:
        return path, requested, False, {
            "ok": False, "error": "只能修改当前正在运行的任务",
            "task_id": requested, "active_task_id": active_id or None,
        }, 409
    return path, requested, running, None, 200


def _runtime_public(document):
    """Return a detached runtime document with obvious secrets redacted."""
    if not isinstance(document, dict):
        return None
    value = _srv()._control_public(copy.deepcopy(document))
    if isinstance(value, dict):
        value.setdefault("applied_semantics", {
            "vla": "next_cycle",
            "watcher_prompt_and_endpoint": "next_judge",
            "watcher_scheme_or_process": "next_run",
        })
    return value


def _runtime_get_payload(task_id=None):
    path, resolved, running, error, code = _runtime_task_context(task_id)
    if error is not None:
        return error, code
    document = runtime_overrides.load(path)
    if document is None:
        return {"ok": False, "task_id": resolved, "running": running,
                "error": "runtime override not found"}, (409 if running else 404)
    return {"ok": True, "task_id": resolved, "running": running,
            "revision": runtime_overrides.revision(document),
            "runtime": _runtime_public(document)}, 200


def _runtime_initial_payload(*, task_id, vla_option, watcher_scheme,
                             watcher_backend, watcher_type, watcher_params,
                             watcher_states, vlm_base_url, vlm_model,
                             enforce_stop, judge_interval_s,
                             confirm_n, thinking,
                             thinking_judge,
                             long_memory_mode=""):
    """Build the launch snapshot shared with motion_loop/watcher children."""
    option = vla_option if isinstance(vla_option, dict) else {}
    from domains.action_ops import _profile_document
    profile = copy.deepcopy(_profile_document(option))
    value = {
        "task_id": str(task_id),
        "vla_backend": str(option.get("id") or ""),
        "vla_uri": str(option.get("uri") or ""),
        "vla_transport": str(option.get("transport") or "harrix-msgpack"),
        "vla_image_passing_mode": str(option.get("image_passing_mode") or "base64"),
        "skip_first_step": option.get("skip_first_step") is not False,
        "rtc": bool(option.get("rtc")),
        "vla_profile": profile or None,
        "watcher_scheme": watcher_scheme or None,
        "watcher_backend": watcher_backend or None,
        "watcher_type": watcher_type or None,
        "watcher_params": copy.deepcopy(watcher_params or {}),
        "watcher_states": list(watcher_states) if watcher_states else None,
        "vlm_base_url": vlm_base_url or None,
        "vlm_model": vlm_model or None,
        "enforce_stop": enforce_stop,
        "judge_interval_s": judge_interval_s or None,
        "confirm_n": confirm_n or None,
        "thinking": thinking,
        "thinking_judge": thinking_judge,
        "long_memory_mode": long_memory_mode or None,
    }
    # sanitize_patch intentionally accepts a narrower execution subset; unknown
    # launch-only metadata remains in the explicit metadata bucket for future
    # readers, never as an implicit executable setting.
    executable = {k: v for k, v in value.items()
                  if k not in {"task_id", "vla_transport", "vla_image_passing_mode",
                               "long_memory_mode"}}
    executable["metadata"] = {
        "vla_transport": value["vla_transport"],
        "vla_image_passing_mode": value["vla_image_passing_mode"],
        "long_memory_mode": value["long_memory_mode"],
    }
    document = runtime_overrides.sanitize_patch(
        executable, task_id=task_id, updated_by="server")
    # Keep the transport/profile metadata at the top level too; child readers
    # ignore fields they do not understand, while card/run exports can reproduce
    # the exact launch contract.
    document.update({
        "vla_transport": value["vla_transport"],
        "vla_image_passing_mode": value["vla_image_passing_mode"],
        "long_memory_mode": value["long_memory_mode"],
    })
    return document


def _runtime_edit_payload(req, path_task_id=None):
    if not isinstance(req, dict):
        return {"ok": False, "error": "invalid json"}, 400
    route_task = str(path_task_id or "").strip()
    body_task = str(req.get("task_id") or "").strip()
    if route_task and body_task and route_task != body_task:
        return {"ok": False, "error": "URL task_id 与请求体 task_id 不一致"}, 400
    path, task_id, running, error, code = _runtime_task_context(
        route_task or body_task or None, require_active=True)
    if error is not None:
        return error, code
    current = runtime_overrides.load(path)
    if current is None:
        return {"ok": False, "task_id": task_id,
                "error": "runtime override not found"}, 409
    expected = req.get("expected_revision",
                      req.get("expectedRevision", req.get("revision")))
    if expected in (None, ""):
        expected = None
    else:
        try:
            expected = int(expected)
        except (TypeError, ValueError):
            return {"ok": False, "error": "expected_revision 必须是整数"}, 400
        if expected < 0:
            return {"ok": False, "error": "expected_revision 不能为负数"}, 400
    patch = req.get("patch") if isinstance(req.get("patch"), dict) else dict(req)
    for key in ("task_id", "expected_revision", "expectedRevision", "revision",
                "owner", "lock_token", "confirm", "operation", "op", "action"):
        patch.pop(key, None)
    # Registry-backed validation.  A runtime switch must never inject an
    # arbitrary endpoint/profile that was not already operator-registered.
    if "vla_backend" in patch or "backend_id" in patch:
        backend_id = str(patch.get("vla_backend", patch.get("backend_id")) or "").strip().lower()
        entry = (_srv()._vla_backends().get("by_id") or {}).get(backend_id)
        if entry is None:
            return {"ok": False, "error": f"未知 VLA 后端：{backend_id}"}, 400
        from data_sources.run_source import active_run_source

        source = active_run_source(_srv())
        if source is not None and source.task_id != task_id:
            return {"ok": False, "error": "运行任务已切换，请刷新状态"}, 409
        resolved = (_srv()._system0_vla_backend(source.machine_id, backend_id,
                                                profile=source.profile_copy())
                    if source is not None else _srv()._system0_vla_backend(None, backend_id))
        from cerebellum_robot.action_catalog import same_connection
        resolved_entry=(_srv()._vla_backends().get("by_id") or {}).get(resolved)
        if not resolved_entry or not same_connection(entry,resolved_entry):
            return {"ok": False, "error": "所选 action 模型连接与当前执行端不兼容"}, 409
        entry=resolved_entry
        from cerebellum_robot.vla_profile import observation_references
        if observation_references(entry):
            choice_args = {"profile": source.profile_copy()} if source is not None else {}
            entry = _srv()._system0_vla_backend(source.machine_id if source is not None else None,
                                               resolved, return_option=True, **choice_args)
            if entry is None:
                return {"ok": False, "error": "所选 action 模型没有可用的 RAP 观测参考系"}, 409
        # A caller may select an id only; URI/profile are copied from the
        # registry so a model cannot smuggle a second endpoint in the same call.
        patch["vla_backend"] = entry["id"]
        patch["vla_uri"] = entry.get("uri")
        from domains.action_ops import _profile_document
        patch["vla_profile"] = copy.deepcopy(_profile_document(entry))
        patch["vla_transport"] = entry.get("transport") or "harrix-msgpack"
        patch["vla_image_passing_mode"] = entry.get("image_passing_mode") or "base64"
        patch["skip_first_step"] = entry.get("skip_first_step") is not False
        patch["rtc"] = bool(entry.get("rtc")) and bool(patch.get("rtc", current.get("rtc")))
    if "vla_uri" in patch and not (patch.get("vla_backend") or current.get("vla_backend")):
        return {"ok": False, "error": "切换 VLA 必须指定已注册的 vla_backend"}, 400
    # Watcher scheme/backend changes can be recorded immediately but changing
    # the running process is intentionally advertised as next_run.  Same-process
    # prompt/endpoint fields are consumed on the next judge boundary.
    if "watcher_states" in patch and patch["watcher_states"] is not None:
        capability = (_srv()._watcher_schemes_payload().get("schemes") or [])
        # Basic vocabulary check here; full per-task capability validation occurs
        # on the next /run and in the watcher itself.
        raw_states = patch["watcher_states"]
        if isinstance(raw_states, str):
            raw_states = [s.strip() for s in raw_states.split(",") if s.strip()]
        if (not isinstance(raw_states, list) or not raw_states
                or any(not re.match(r"^[a-z][a-z0-9_-]{0,31}$", str(s).lower())
                       for s in raw_states)):
            return {"ok": False, "error": "watcher_states 含未知状态"}, 400
        patch["watcher_states"] = list(dict.fromkeys(str(s).lower() for s in raw_states))
    try:
        document, changed = runtime_overrides.mutate(
            path, patch, expected_revision=expected, task_id=task_id,
            updated_by=str(req.get("updated_by") or req.get("owner") or "runtime-api"),
        )
    except runtime_overrides.RuntimeRevisionConflict as exc:
        latest = runtime_overrides.load(path)
        return {
            "ok": False, "error": "runtime revision conflict",
            "task_id": task_id, "expected_revision": exc.expected,
            "current_revision": exc.actual,
            "runtime": _runtime_public(latest),
        }, 409
    except runtime_overrides.RuntimeOverrideError as exc:
        return {"ok": False, "error": str(exc), "task_id": task_id}, 400
    if document is None:
        return {"ok": False, "error": "runtime override not found", "task_id": task_id}, 409
    with _srv()._state_lock:
        if _srv()._active.get("task_id") == task_id:
            _srv()._active["runtime_revision"] = runtime_overrides.revision(document)
            _srv()._active["runtime_overrides"] = _runtime_public(document)
            if document.get("vla_backend"):
                _srv()._active["vla_backend"] = document.get("vla_backend")
            if document.get("vla_uri"):
                _srv()._active["vla_uri"] = document.get("vla_uri")
            if document.get("watcher_scheme"):
                _srv()._active["watcher_scheme"] = document.get("watcher_scheme")
            if document.get("watcher_backend"):
                _srv()._active["watcher_backend"] = document.get("watcher_backend")
    _srv()._run_meta_patch(task_id, {
        "runtime_revision": runtime_overrides.revision(document),
        "runtime_overrides": _runtime_public(document),
        "runtime_last_mutation": {"at": time.time(), "changed": bool(changed)},
    })
    response = {"ok": True, "task_id": task_id, "running": True,
                "revision": runtime_overrides.revision(document),
                "changed": bool(changed), "runtime": _runtime_public(document),
                "applied": {
                    "vla": "next_cycle",
                    "watcher_prompt_and_endpoint": "next_judge",
                    "watcher_scheme_or_process": "next_run",
                }}
    return response, 200
