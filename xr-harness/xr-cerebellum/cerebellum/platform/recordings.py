"""Platform-owned task recording, packaging, playback and finalization.

System 1 owns the task package and samples System 0 through read-only RPCs.
Remote vendor recording/export is retained only as a compatibility path for
already-running legacy tasks. Measured motion history is owned by
trajectory_replay; robot-side paths, replay stores and controller modules are
never consumed by new tasks.
"""

from __future__ import annotations

import base64
import glob
import hashlib
import json
import bisect
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import zipfile
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

import data_sources.json_store as json_store  # noqa: E402  原子写 tmp+os.replace / dict-or-None 尽力读
import motion_client  # noqa: E402  进程级常驻 motion gRPC channel
# 回放时间线三轨道纯构建器（零 IO）：_recording_timeline 读盘后把解析好的事件
# 列表交给它组装——规则与「为什么」见该模块头注释。
import replay_timeline  # noqa: E402
# task_id 白名单（字母数字开头 + . _ - 等，见 run_request 头注释）：/recordings、
# /runs 资产路径拼接前先过白名单，杜绝目录穿越读任意路径。
from run_request import _valid_task_id  # noqa: E402
# grounding 工件目录（_recording_attach_grounding 把 <grounding>/<id>/ 整目录
# 拷进回放包，包内 manifest 记 grounding_id 供溯源）。
from grounding import grounding_dir as _grounding_dir  # noqa: E402

import standard_bag
import standard_bag_repair  # noqa: E402  历史包标准 bag 补账/补导（崩窗收尾自愈）
from data_sources.data_root import data_path  # noqa: E402  数据根统一解析（缺省不再钉 /data）
import standard_bag_upload  # noqa: E402  云端 rosbag-parse 标准 bag 导出（rosbags 懒加载）

from cerebellum_robot.motion_pb2 import (
    CheckRecordBagRequest, DeleteRecordBagsRequest,
    ListRecordBagsRequest, StopRecordRequest,
)
import trajectory_replay
import device_recording
from platform_recording import PlatformRecorder
import recording_clock
from recording_profile import recording_link, session_index
import native_simulation_video

# 与 server.py 同读 CEREBELLUM_RUNS_ROOT / CEREBELLUM_MAIL_OUTBOX /
# CEREBELLUM_MOTION_ADDR env（run_request.RUNS_ROOT 同款「两侧 import 时求值、
# 运行期无人重绑」约定）：_recording_timeline 读 run 目录的 run.json/watcher.log，
# _archive_task_files 拷 takeover 审计、_recording_start 记 mail 起始偏移，
# _stub 与 server._stub 共享 motion_client 的同一条常驻 channel。
RUNS_ROOT = os.environ.get(
    "CEREBELLUM_RUNS_ROOT", data_path("cerebellum_runs")
)
MAIL_OUTBOX = os.environ.get(
    "CEREBELLUM_MAIL_OUTBOX", data_path("cerebellum_mail.jsonl")
)
CEREBELLUM_MOTION_ADDR = os.environ.get(
    "CEREBELLUM_MOTION_ADDR", "127.0.0.1:50055"
)
_MOTION_ADDR_PROVIDER = None


def set_motion_addr_provider(provider):
    """Route replay-package RPCs through the currently selected System 0."""
    global _MOTION_ADDR_PROVIDER
    _MOTION_ADDR_PROVIDER = provider


def _rpc_status_name(exc):
    """Return a gRPC status name without importing grpc in the hot path.

    The platform is also unit-tested with small fake stubs, so recovery must
    recognise real ``grpc.RpcError`` instances and test doubles alike.
    """
    try:
        code = exc.code()
    except (AttributeError, TypeError):
        return ""
    return str(getattr(code, "name", code) or "").upper()


def _motion_rpc_with_recovery(stub, method_name, request, timeout, *, label, address=None):
    """Call a setup RPC once more after a transient motion-channel timeout.

    StartRecord uses a stable request_id, making
    these initialization calls idempotent from the platform's perspective.
    We therefore retry exactly once, after dropping the cached channel.  No
    arbitrary motion command is retried here.
    """
    address = address or _motion_address()
    current = stub
    for attempt in range(2):
        try:
            return getattr(current, method_name)(request, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - RPC implementations vary
            status = _rpc_status_name(exc)
            if attempt or status not in {"DEADLINE_EXCEEDED", "UNAVAILABLE"}:
                raise
            # A deadline can leave the client channel in a bad connectivity
            # state. Reset is best effort; the second call remains bounded by
            # the caller's timeout and will surface a truthful failure.
            try:
                motion_client.reset(address)
            except Exception:
                pass
            try:
                current = motion_client.stub(address)
            except Exception:
                current = stub
            print(
                f"[motion-recovery] {label} {status}; retrying once",
                flush=True,
            )


def _run_dir(task_id):
    """run 目录路径（server._run_dir 的同款约定副本，白名单前置）。

    timeline 与归档只在读侧/拷贝侧使用；server 侧同名函数仍是 run 生命周期的
    权威实现（_launch_run/收割/日志端点），两侧同读一个 env，值恒一致。"""
    if not _valid_task_id(task_id):
        raise ValueError("invalid task_id")
    return os.path.join(RUNS_ROOT, task_id)


def _run_file(task_id, name):
    return os.path.join(_run_dir(task_id), name)


def _write_manifest(path, value):
    """录制包内 JSON 落盘（manifest/state）。

    server._write_json 的壳体副作用只有人工辅助哨兵缓存打穿一种（缓存键是
    /tmp/vla_<kind>_<task> 形态的哨兵路径，与本模块 RECORDINGS_ROOT 下的包内
    路径永不相等），故这里直接走 json_store.write_json 原语，序列化输出与
    server 侧逐字一致（ensure_ascii=False + indent=2 + 末尾换行）。"""
    json_store.write_json(path, value)


def _motion_address():
    return (_MOTION_ADDR_PROVIDER() if _MOTION_ADDR_PROVIDER is not None
            else CEREBELLUM_MOTION_ADDR)


def _context_stub(ctx, timeout):
    """A recording may finish after the user selects a different adapter."""
    address = ctx.get("motion_addr")
    return (motion_client.stub(address), timeout) if address else _stub(timeout)



def _stub(timeout=5.0):
    """与 server._stub 同款：进程级常驻 stub（motion_client 按地址缓存、断线
    自动重连），签名与返回值 (stub, timeout) 不变；两侧共享同一条 channel。"""
    return motion_client.stub(_motion_address()), timeout










# Task replay packages. EVERY run gets one (logs, mail slice, manifest, zip) so the
# history tab can always download a replay bundle. Production media is captured by
# the platform-owned ReplayStore (synchronised camera JPEGs, robot state and command
# trajectory) and encoded locally; the optional legacy vendor bag is only an explicit
# compatibility backend and is never the source of truth for the WebUI replay.
RECORDINGS_ROOT = os.environ.get(
    "CEREBELLUM_RECORDINGS_ROOT", data_path("task_packages")
)
REPLAY_SAMPLE_HZ = float(os.environ.get("CEREBELLUM_REPLAY_SAMPLE_HZ", "10"))


RECORD_CAMERA_NAMES = ("front", "left", "right")
RECORD_CAMERA_FILES = {
    "front": "camera_front.jpg",
    "left": "camera_left.jpg",
    "right": "camera_right.jpg",
}


def _recording_dir(task_id):
    if not _valid_task_id(task_id):
        raise ValueError("invalid task_id")
    return os.path.join(RECORDINGS_ROOT, task_id)


class RecordingGenerationConflict(RuntimeError):
    """A same-task rerun arrived while the previous generation still owns it."""


# One active package generation per task_id.  A run thread releases motion
# admission before collect/finalize finishes, so a same-task rerun can arrive
# while the old recorder is frozen but its writer/finalizer is still alive.
# Reject that bounded transition instead of letting two generations race the
# same package directory.  Entries are removed only when the writer is gone or
# finalization has a conclusion.
_RECORDING_GENERATIONS: dict[str, dict] = {}
_RECORDING_GENERATIONS_LOCK = threading.Lock()


def _recording_generation_token(ctx):
    return str((ctx or {}).get("recording_generation")
               or (ctx or {}).get("record_request_id") or "")


def _recording_generation_begin(task_id, token, package_dir):
    """Register a new package generation or reject a live predecessor."""
    with _RECORDING_GENERATIONS_LOCK:
        previous = _RECORDING_GENERATIONS.get(task_id)
        if previous is not None:
            # Even a writer that already stopped keeps the generation until its
            # finalizer has a conclusion: collect/finalize still writes the
            # package, and a same-task start would otherwise delete it.
            raise RecordingGenerationConflict(
                f"recording generation {previous.get('token') or '?'} for "
                f"{task_id} is still active; retry after it finishes")
        _RECORDING_GENERATIONS[task_id] = {
            "token": token,
            "package_dir": str(package_dir),
            "writer_done": False,
            "finalizer_started": False,
        }
    return token


def _recording_generation_can_replace(task_id, token):
    """A non-terminal stamped package is never replaceable.

    Its writer may have stopped, but collect/finalize still owns the package
    until the manifest reaches a terminal state.  After a process restart the
    in-memory registry is empty, so the on-disk status is the only safe guard.
    """
    del task_id, token
    return False


def _recording_generation_writer_done(task_id, token, stopped=True):
    if not stopped:
        return
    with _RECORDING_GENERATIONS_LOCK:
        entry = _RECORDING_GENERATIONS.get(task_id)
        if entry is not None and entry.get("token") == token:
            entry["writer_done"] = True


def _recording_generation_finalize_start(task_id, token):
    with _RECORDING_GENERATIONS_LOCK:
        entry = _RECORDING_GENERATIONS.get(task_id)
        if entry is not None and entry.get("token") == token:
            entry["finalizer_started"] = True


def _recording_generation_finalize_end(task_id, token=None):
    with _RECORDING_GENERATIONS_LOCK:
        entry = _RECORDING_GENERATIONS.get(task_id)
        if entry is None:
            return
        if token and entry.get("token") != token:
            return
    # A deferred queue attempt or a stale callback is not completion. Read
    # outside the registry lock so disk latency does not block other tasks.
    manifest = json_store.read_dict(os.path.join(entry['package_dir'], 'manifest.json')) or {}
    if (manifest.get('status') not in ('ready', 'error')
            or manifest.get('record_request_id') != entry.get('token')):
        return
    with _RECORDING_GENERATIONS_LOCK:
        if _RECORDING_GENERATIONS.get(task_id) is not entry:
            return
        # Finalization with a stuck writer is not a release: the old writer can
        # still mutate the package, so a same-task rerun must stay rejected.
        if entry.get("finalizer_started") and entry.get("writer_done"):
            _RECORDING_GENERATIONS.pop(task_id, None)


def _recording_generation_abort(task_id, token):
    with _RECORDING_GENERATIONS_LOCK:
        entry = _RECORDING_GENERATIONS.get(task_id)
        if entry is not None and entry.get("token") == token:
            _RECORDING_GENERATIONS.pop(task_id, None)


def _recording_generation_reject_stale_package(task_id, package_dir, token):
    """Refuse to delete a non-terminal package from an unknown generation.

    Before a process restart the in-memory registry catches this earlier.  The
    on-disk check keeps the same safety across restarts: only a generation whose
    writer is already gone and whose finalizer never started may be replaced.
    Legacy packages without the generation stamp keep the old replace behavior.
    """
    manifest = json_store.read_dict(
        os.path.join(package_dir, "manifest.json")) or {}
    status = str(manifest.get("status") or "")
    previous = str(manifest.get("record_request_id") or "")
    if status not in ("recording", "finalizing") or not previous:
        return
    if not _recording_generation_can_replace(task_id, previous):
        raise RecordingGenerationConflict(
            f"package {task_id} is {status} for generation {previous}; "
            "refusing to replace it while that generation is still finishing")


def _load_card_snapshot(card_id):
    """数采溯源增强（2026-09-16 用户定调）：run 启动时把整卡快照进 ctx——
    此后卡片被改/删，本包 manifest 仍自证「当时运行的卡片」全文。
    卡片 JSON 自身即 trusted 仓内文档（save_card 已清洗）；装载失败静默
    None——快照是溯源增强，绝不阻断录制。"""
    try:
        import data_sources.task_cards as task_cards
        return task_cards.load_card(card_id)
    except Exception:  # noqa: BLE001
        return None


def _recording_action_gateway():
    """Return the process-wide command gateway (observer fanout owner)."""
    server = sys.modules.get("server")
    service = getattr(server, "_command_service", None) if server else None
    return getattr(service, "gateway", None)


def _recording_action_buffer(motion_addr, *, started_ms=None):
    """Shared run/independent action-window gate factory.

    The source reader is still the recorder's existing ObservationStore/Frames
    fanout; this only owns evidence and frame admission, never RAP reads or
    motion ownership.
    """
    from action_recording import ActionWindowBuffer
    return ActionWindowBuffer(
        enabled=True,
        endpoint=str(motion_addr or ""),
        started_ms=(int(started_ms) if started_ms is not None
                    else int(time.time() * 1000)),
        now_ms=lambda: int(time.time() * 1000),
    )


def _recording_attach_action_observer(ctx, buffer, gateway=None):
    gateway = gateway or _recording_action_gateway()
    if gateway is None:
        return None
    observer = buffer.observe
    gateway.add_action_observer(observer)
    ctx["action_gateway"] = gateway
    ctx["action_observer"] = observer
    return gateway


def _recording_detach_action_observer(ctx):
    """Idempotent observer teardown for every run/finalize/error path."""
    if not isinstance(ctx, dict):
        return False
    gateway = ctx.pop("action_gateway", None)
    observer = ctx.pop("action_observer", None)
    if gateway is None or observer is None:
        return False
    try:
        gateway.remove_action_observer(observer)
    except Exception:  # noqa: BLE001 - teardown must not block finalize
        return False
    return True


def _recording_start(task_id, instruction, task, detail, cycles, record_video=False,
                     capture_replay=False, stream_state_available=False,
                     card_id=None, operator_id=None, auto_upload=False,
                     action_layout=trajectory_replay.EE_LAYOUT,
                     state_gripper_range=(0, 1), action_gripper_range=(0, 1),
                     media_stream_base="", recording_quality=None,
                     recording_custom=None, record_skip=None, pause_probe=None,
                     motion_addr=None, action_buffer=None, clock_final_fence=True,
                     replay_execution_source=None, recording_mode=None,
                     brain_session_id=None):
    """Create task logs and optionally start the platform sampler and state history.

    ``record_video`` controls whether the native camera/state media is retained
    and encoded. Replay is a control feature and must still capture from the
    first task frame when video recording is disabled.

    ``card_id``/``operator_id`` 是数采溯源对（任务卡片批次 3b）：随包落 manifest，
    空则整个键省略——包离开本机后唯一能自证「按哪张卡、谁采的」的就是这份
    manifest（run.json 留在 RUNS_ROOT，不随包走）。
    """
    if recording_mode is not None:
        record_video = True
    package_dir = _recording_dir(task_id)
    record_request_id = uuid.uuid4().hex
    os.makedirs(RECORDINGS_ROOT, exist_ok=True)
    if os.path.exists(package_dir):
        _recording_generation_reject_stale_package(
            task_id, package_dir, record_request_id)
    _recording_generation_begin(task_id, record_request_id, package_dir)
    try:
        if os.path.exists(package_dir):
            # A rerun of the same task_id restarts its run-dir logs (see the tail
            # `generation` stamp); the default-per-run package mirrors that: the stale
            # package is replaced rather than blocking the rerun.
            shutil.rmtree(package_dir, ignore_errors=True)
        os.makedirs(package_dir)
        started_ms = int(time.time() * 1000)
        mail_start = 0
        try:
            mail_start = os.path.getsize(MAIL_OUTBOX)
        except OSError:
            pass
        bag_name = f"cerebellum_{task_id}_{record_request_id[:12]}"[:160]
        card_snapshot = _load_card_snapshot(card_id) if card_id else None
        ctx = {
            "task_id": task_id,
            "instruction": instruction,
            "task": task,
            "detail": detail,
            "cycles": cycles,
            "record_video": bool(record_video),
            "recording_mode": recording_mode,
            "brain_session_id": brain_session_id,
            "defer_standard_bag": (recording_mode is None and bool(record_video)
                                   and _defer_standard_bag()),
            "record_skip": replay_timeline.normalize_record_skip_flags(record_skip),
            # Recordings are an application concern owned by System 1.  The
            # selected System 0 is queried for state/observations only; it never
            # receives StartRecord/StopRecord for a task package.
            "record_vendor": False,
            "record_device": False,
            "platform_capture": bool(record_video),
            "platform_recording": {},
            "media_stream_base": str(media_stream_base or ""),
            "capture_replay": bool(capture_replay),
            # 自动上传（用户 2026-09-16 定调，默认关）：收尾是否自动入上传队列。
            "auto_upload": bool(auto_upload) and recording_mode != "log",
            "card_id": card_id,
            # 整卡快照（启动时定格）：随包落 manifest，卡片后改/删不影响本包自证。
            "card_snapshot": card_snapshot,
            "operator_id": operator_id,
            "package_dir": package_dir,
            "started_ms": started_ms,
            "mail_start": mail_start,
            "bag_name": bag_name,
            "record_request_id": record_request_id,
            # Package-identity guard for same-task reruns and stale finalizers.
            "recording_generation": record_request_id,
            "recording_token": "",
            "sample_root": "",
            "vendor_record": {},
            "replay_start": {},
            "clock_final_fence": bool(clock_final_fence),
        }
        _write_manifest(os.path.join(package_dir, "manifest.json"), {
            "schema_version": 1,
            "task_id": task_id,
            "record_request_id": record_request_id,
            "status": "recording",
            "recording": True,
            "record_video": bool(record_video),
            **({"bag_export": {"mode": "on_demand"}} if ctx["defer_standard_bag"] else {}),
            "instruction": instruction,
            "task": task,
            "detail": detail,
            "cycles": cycles,
            "started_at_unix_ms": started_ms,
            **recording_link(ctx),
            # 数采溯源对（空则整个键省略：非数采包保持旧 manifest 形状）。
            **({"card_id": card_id} if card_id else {}),
            **({"card_snapshot": card_snapshot} if card_snapshot else {}),
            **({"operator_id": operator_id} if operator_id else {}),
        })
        # Independent sessions pin the endpoint that was resolved at start;
        # run recordings keep the historical selected-System0 default.
        ctx["motion_addr"] = str(motion_addr or _motion_address())
        ctx["action_buffer"] = action_buffer
        recording_clock.start(ctx)
        if action_buffer is not None and getattr(action_buffer, "started_ms", None) is None:
            action_buffer.started_ms = started_ms
        try:
            if ctx["platform_capture"]:
                # The sampler writes only below this task's platform-owned package.
                # It starts before the run is launched so the first observation is
                # part of the replay timeline.
                ctx["platform_recorder"] = PlatformRecorder(
                    task_id, ctx["motion_addr"], package_dir,
                    media_stream_base=ctx["media_stream_base"],
                    **({"pause_probe": pause_probe, "sparse_pause": ctx["record_skip"]["pause"] and recording_mode != "collection"}
                       if pause_probe is not None else {}),
                    action_buffer=action_buffer,
                    **({"recording_mode": recording_mode} if recording_mode else {}),
                    on_stopped=lambda stopped: _recording_generation_writer_done(
                        task_id, record_request_id, stopped)).start()
                ctx["recording_policy"] = dict(ctx["platform_recorder"].policy)
            if capture_replay:
                trajectory = trajectory_replay.begin(task_id, ctx["motion_addr"], action_layout, package_dir,
                                                     stream_state_available=stream_state_available,
                                                     state_gripper_range=state_gripper_range,
                                                     action_gripper_range=action_gripper_range,
                                                     **({"execution_source": replay_execution_source}
                                                        if replay_execution_source is not None else {}))
                ctx["platform_trajectory_id"] = trajectory.capture_id
            if brain_session_id and record_video:
                index = session_index(RECORDINGS_ROOT, brain_session_id)
                index.mkdir(parents=True, exist_ok=True)
                _write_manifest(index / task_id,
                                {"record_request_id": record_request_id})
            ready_ns = (ctx.get("platform_recorder").metadata().get("capture_ready_unix_ns")
                        if brain_session_id and ctx.get("platform_recorder")
                        else None)
            if ready_ns:
                ctx["capture_started_ms"] = ready_ns // 1_000_000
            ctx["replay_start"] = {
                "source": "platform_state_history", "running": bool(capture_replay),
                "trajectory_source": "measured_state", "owner": task_id,
            }
            _write_manifest(os.path.join(package_dir, "manifest.json"), {
                "schema_version": 1,
                "task_id": task_id,
                "record_request_id": record_request_id,
                "status": "recording",
                "recording": True,
                "record_video": bool(record_video),
                **({"bag_export": {"mode": "on_demand"}} if ctx["defer_standard_bag"] else {}),
                "instruction": instruction,
                "task": task,
                "detail": detail,
                "cycles": cycles,
                "started_at_unix_ms": started_ms,
                **recording_link(ctx),
                # 数采溯源二写同形状（card_id/card_snapshot/operator_id 不随
                # vendor/replay 段覆写丢失；finalize 再定格一次）。
                **({"card_id": card_id} if card_id else {}),
                **({"card_snapshot": card_snapshot} if card_snapshot else {}),
                **({"operator_id": operator_id} if operator_id else {}),
                "vendor_record": ctx["vendor_record"],
                "replay": ctx["replay_start"],
            })
            return ctx
        except Exception:
            recording_clock.freeze(ctx)
            recorder = ctx.pop("platform_recorder", None)
            if recorder is not None:
                try:
                    recorder.stop()
                except Exception:
                    pass
            if ctx.get("platform_trajectory_id"):
                trajectory_replay.finish(task_id, ctx["platform_trajectory_id"])
            shutil.rmtree(package_dir, ignore_errors=True)
            raise
    except BaseException:
        if 'ctx' in locals() and ctx.get('_clock_owner'):
            recording_clock.freeze(ctx)
        _recording_generation_abort(task_id, record_request_id)
        raise




def _prune_log_frames(package_dir, samples):
    """Discard temporary camera media after the three replay videos are published."""
    for sample in samples:
        name = os.path.basename(sample.get("path") or "")
        if not _SAMPLE_DIR_RE.fullmatch(name):
            continue
        directory = Path(package_dir) / "frames" / name
        document = json_store.read_dict(directory / "sample.json") or {}
        images = document.get("images")
        if not isinstance(images, dict):
            continue
        for image in images.values():
            if not isinstance(image, dict):
                continue
            for key in ("file", "source_file"):
                filename = image.get(key)
                if isinstance(filename, str) and filename and filename == os.path.basename(filename):
                    (directory / filename).unlink(missing_ok=True)


def _manifest_mark_finalizing(package_dir, ended_ms=None):
    """收割信号：manifest.status recording → finalizing（任务终局已定，包与
    视频尚在收尾/编码——回看页据此显示「编码打包中」并自动刷新，而不是旧
    的「录制视频未生成（无帧样本）」死文案；run-212953592991 类问：任务
    结束数分钟、回看页仍无视频，即此窗口）。

    只从 recording 翻牌（ready/error 终态绝不动）；同 freeze/finish 纪律：
    尽力而为，失败只悄然略过，绝不上抛打断收割主链。"""
    try:
        manifest_path = os.path.join(package_dir, "manifest.json")
        manifest = json_store.read_dict(manifest_path) or {}
        if manifest.get("status") == "recording":
            manifest["status"] = "finalizing"
            if ended_ms is not None:
                manifest["ended_at_unix_ms"] = ended_ms
            _write_manifest(manifest_path, manifest)
    except (OSError, ValueError):
        pass


# sweep 的「本进程内已重排过」记忆（key=queue 实例 id）：重扫幂等只对返回值
# 生效——enqueue 本身已幂等（同 task 原样返回），这里只防 requeued 列表重复。
_queue_swept: dict = {}


def sweep_interrupted_recordings(queue=None):
    """平台启动清扫：进程一启动，上一进程的录制包不可能还「活着」。

    收尾队列化（2026-09-16）后的语义分两档：
    - ``finalizing``（collect 已完成、定稿被重启掐断）→ **重新入队**：
      frames/state/tail 都在盘上，_finalize_rebuild_ctx 能完整重建——
      收尾不丢靠队列，不再一棍子标 error；
    - ``recording``（从未冻结：run 还在跑就被掐）→ 如实改写 status=error
      并在 errors 里留说明——没有 collect 的落盘，无物可收尾。

    返回 {"requeued": [...], "interrupted": [...]}（interrupted = 标 error 的）。
    ``queue`` 参数供测试注入；缺省 lazy import finalize_queue.default_queue()
    （入队失败兜底回落 error 翻牌——诚实降级，绝不丢账）。"""
    requeued = []
    interrupted = []
    for path in glob.glob(os.path.join(RECORDINGS_ROOT, "*", "manifest.json")):
        task_id = os.path.basename(os.path.dirname(path))
        if not _valid_task_id(task_id):
            continue
        try:
            manifest = json_store.read_dict(path)
        except (OSError, ValueError):
            continue
        if not manifest:
            continue
        stale = manifest.get("status")
        if stale not in ("recording", "finalizing"):
            continue
        if stale == "finalizing":
            try:
                if queue is None:
                    import finalize_queue
                    queue = finalize_queue.default_queue()
                # 幂等：pending/finalizing 的包 enqueue 原样返回不重复入队；
                # done/failed 的包若 manifest 仍是 finalizing，按队列终局
                # 翻牌兜底。返回值反映「本次新入队/新翻牌」，重扫幂等。
                rec = queue.enqueue(task_id, os.path.dirname(path))
                state = str(rec.get("state") or "")
                if state in ("done", "failed"):
                    raise RuntimeError(
                        "queue record %s for %s" % (state, task_id))
                _queue_swept.setdefault(id(queue), set())
                seen = _queue_swept[id(queue)]
                if task_id not in seen:
                    seen.add(task_id)
                    requeued.append(task_id)
                continue
            except Exception as exc:  # noqa: BLE001 - 入队失败回落 error 翻牌
                print(f"[finalize-queue] sweep requeue failed for {task_id}: "
                      f"{type(exc).__name__}: {exc}", flush=True)
        manifest["status"] = "error"
        errors = manifest.setdefault("errors", [])
        if not isinstance(errors, list):
            errors = manifest["errors"] = []
        errors.append(
            f"platform restarted during package finalization "
            f"(stale status: {stale}); videos were not finished")
        try:
            _write_manifest(path, manifest)
            interrupted.append(task_id)
        except (OSError, ValueError):
            pass
    return {"requeued": requeued, "interrupted": interrupted}


# ---- 磁盘水位（2026-09-15 生产站点/14434：磁盘 94%/89% 是全天卡顿与
# OOM 的帮凶——收尾 IO、swap、日志全被拖住）。策略三层保守：
#   1. 只删可再生物：先删下载 zip（_build_package_zip 可随时重建），再删
#      「已确认上云」的 standard bag tar（audit 里有 ok=true 记录）；
#   2. 删除资格 = 包已终态（ready）且超过最短保留期（默认 24h）——今天的
#      数据永远不动，recording/finalizing/error 与无 manifest 的包一律跳过；
#   3. 整包删除默认关（CEREBELLUM_RECORDING_DELETE_PACKAGES=1 才开）——
#      run.json/watcher.log 等审计小文件无替代来源，删整包是显式决策。
# 每次动作落 <RECORDINGS_ROOT>/watermark.jsonl 审计；函数绝不抛异常。
WATERMARK_GB = float(os.environ.get(
    "CEREBELLUM_RECORDING_WATERMARK_GB", "20"))
WATERMARK_MIN_AGE_H = float(os.environ.get(
    "CEREBELLUM_RECORDING_WATERMARK_MIN_AGE_H", "24"))
WATERMARK_DELETE_PACKAGES = str(os.environ.get(
    "CEREBELLUM_RECORDING_DELETE_PACKAGES", "0")
).strip().lower() in ("1", "true", "yes", "on")
_WATERMARK_AUDIT = "watermark.jsonl"


def _fs_free_bytes(path):
    try:
        stat = os.statvfs(path)
        return stat.f_bavail * stat.f_frsize
    except OSError:
        return None


def _package_bag_uploaded(package_dir):
    """包内 standard_bag_upload.jsonl 是否有任一成功记录（ok=true）。

    没有审计文件或有文件但无成功记录都视为未上传——tar 是训练侧导出物，
    宁可水位告警也不删一份没上云的数采主档。"""
    audit_path = os.path.join(package_dir, "standard_bag_upload.jsonl")
    try:
        with open(audit_path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("ok") is True:
                    return True
    except OSError:
        return False
    return False


def _watermark_audit(action, root=None, **fields):
    """水位动作审计：一行 JSONL + 一条 stdout，永不抛。"""
    entry = {"ts": time.time(), "action": action}
    entry.update(fields)
    print(f"[watermark] {action} {fields}", flush=True)
    try:
        with open(os.path.join(root or RECORDINGS_ROOT, _WATERMARK_AUDIT),
                  "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def enforce_recordings_watermark(*, watermark_gb=None, min_age_h=None,
                                 delete_packages=None, root=None,
                                 _free_bytes=None, _now=None):
    """水位执行器：磁盘可用 < 阈值时按保守顺序回收空间，返回摘要 dict。

    参数注入面（watermark_gb/min_age_h/delete_packages/root/_free_bytes/_now）
    供测试与 /system 观察复用；缺省读模块常量（env 决定）。返回：
    {triggered, free_bytes, watermark_bytes, freed_bytes,
     actions: [{task_id, artifact, bytes}], skipped: {reason: count}}
    绝不抛异常——本函数跑在收尾/启动的后台路径上，失败只进审计。"""
    root = root or RECORDINGS_ROOT
    watermark = WATERMARK_GB if watermark_gb is None else float(watermark_gb)
    min_age = (WATERMARK_MIN_AGE_H if min_age_h is None
               else float(min_age_h))
    full_delete = (WATERMARK_DELETE_PACKAGES if delete_packages is None
                   else bool(delete_packages))
    free_fn = _free_bytes or _fs_free_bytes
    now = time.time() if _now is None else float(_now)
    watermark_bytes = int(max(0.0, watermark) * 1024 ** 3)
    free = free_fn(root)
    summary = {"triggered": False, "free_bytes": free,
               "watermark_bytes": watermark_bytes, "freed_bytes": 0,
               "actions": [], "skipped": {}}
    if free is None or watermark <= 0 or free >= watermark_bytes:
        return summary
    summary["triggered"] = True

    def _skip(reason):
        summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1

    def _reclaimed(size):
        summary["freed_bytes"] += int(size)

    # 候选包：终态 ready + 超过最短保留期，按 manifest mtime 从老到新。
    candidates = []
    for path in glob.glob(os.path.join(root, "*", "manifest.json")):
        task_id = os.path.basename(os.path.dirname(path))
        if not _valid_task_id(task_id):
            continue
        try:
            manifest = json_store.read_dict(path)
        except (OSError, ValueError):
            _skip("manifest_unreadable")
            continue
        if not manifest:
            _skip("manifest_empty")
            continue
        if manifest.get("status") != "ready":
            # recording/finalizing（活包）与 error（可能缺产物，删了更难对账）
            # 都不动：水位回收只针对完整终态包。
            _skip(f"status={manifest.get('status') or 'unknown'}")
            continue
        try:
            age_h = (now - os.path.getmtime(path)) / 3600.0
        except OSError:
            _skip("mtime")
            continue
        if age_h < min_age:
            _skip("too_young")
            continue
        candidates.append((os.path.getmtime(path), task_id,
                           os.path.dirname(path)))

    for _, task_id, package_dir in sorted(candidates):
        if (free_fn(root) or 0) >= watermark_bytes:
            break

        def _try_remove(name, audit_action):
            """删包根单个文件并记账；返回是否删成。"""
            path = os.path.join(package_dir, name)
            try:
                if not os.path.isfile(path):
                    return False
                size = os.path.getsize(path)
                os.remove(path)
            except OSError:
                return False
            _reclaimed(size)
            summary["actions"].append(
                {"task_id": task_id, "artifact": name, "bytes": size})
            _watermark_audit(audit_action, root=root, task_id=task_id,
                             artifact=name, bytes=size)
            return True

        # 两遍扫而非单遍 if/elif：listdir 顺序不定，单遍会让同包内的 tar
        # 先于 zip 被删——顺序承诺（可再生的 zip 先走）必须跨文件类型成立。
        # 顺序 1：下载 zip（_build_package_zip 可由包目录随时重建，零数据损失）。
        if (free_fn(root) or 0) < watermark_bytes:
            for name in sorted(os.listdir(package_dir)):
                if (free_fn(root) or 0) >= watermark_bytes:
                    break
                if name.endswith(".zip"):
                    _try_remove(name, "delete_zip")
        # 顺序 2：已上云的 standard bag tar（audit 有 ok=true，云端有等价物）。
        if (free_fn(root) or 0) < watermark_bytes \
                and _package_bag_uploaded(package_dir):
            for name in sorted(os.listdir(package_dir)):
                if (free_fn(root) or 0) >= watermark_bytes:
                    break
                if name.endswith(".tar"):
                    _try_remove(name, "delete_uploaded_tar")
        if full_delete and (free_fn(root) or 0) < watermark_bytes:
            try:
                size = sum(
                    os.path.getsize(os.path.join(dirpath, name))
                    for dirpath, _, names in os.walk(package_dir)
                    for name in names)
                shutil.rmtree(package_dir, ignore_errors=True)
            except OSError:
                continue
            _reclaimed(size)
            summary["actions"].append(
                {"task_id": task_id, "artifact": "<package>", "bytes": size})
            _watermark_audit("delete_package", root=root, task_id=task_id,
                             bytes=size)

    if (free_fn(root) or 0) < watermark_bytes:
        # 有资格的都删完了仍低于水位：如实告警（磁盘增长主因可能不在包目录，
        # 比如未上传的 tar 堆积——那是「去配置上传」的运维动作，不是删除动作）。
        _watermark_audit("still_below_watermark", root=root,
                         free_bytes=free_fn(root),
                         watermark_bytes=watermark_bytes,
                         skipped=summary["skipped"])
    summary["free_bytes"] = free_fn(root)
    return summary


def _watermark_check_async():
    """后台线程跑一次水位检查（收尾完成/平台启动路径复用，绝不阻塞调用方）。"""
    def _run():
        try:
            enforce_recordings_watermark()
        except Exception as exc:  # noqa: BLE001 - 诊断设施失败绝不外溢
            print(f"[watermark] check failed: {type(exc).__name__}: {exc}",
                  flush=True)
    thread = threading.Thread(target=_run, name="recordings-watermark",
                               daemon=True)
    thread.start()
    return thread


def _recording_freeze(ctx):
    """Freeze this task's platform-owned samplers without joining them.

    The recorder's fast ``freeze()`` closes the sample interval immediately
    (fixed timestamp, no later commit), but deliberately keeps the recorder
    instance in ``ctx``.  The blocking join, archive-consumed flush and
    committed-sample snapshot happen later in ``_recording_collect`` after
    motion admission has been released, so a slow camera/RPC cannot delay the
    stop/restart path.

    A declared simulation clock also takes a bounded (750 ms maximum) final
    shared-state fence while motion admission is still held. It cannot read
    the next task's world progress during later asynchronous collection.

    New recordings only stop the local platform sampler.  The guarded
    ``recording_token`` branch is retained for packages started by an older
    deployment and is never populated by the current start path.  Repeated
    calls are idempotent; stop failures remain visible in the package.  A
    legacy recorder without ``freeze()`` keeps the old blocking fallback.
    """
    if ctx.get("freeze_ms") is not None:
        return ctx["freeze_ms"]
    _recording_detach_action_observer(ctx)
    ctx["freeze_ms"] = int(time.time() * 1000)
    recording_clock.freeze(ctx)
    # 任务终局已定：这一刻就把包状态翻成「收尾中」——后续厂商停 bag/编码
    # 要数分钟，回看页在等待窗口内显示「编码打包中」并轮询自动刷新。
    errors = []
    recorder = ctx.get("platform_recorder")
    if recorder is not None:
        freeze = getattr(recorder, "freeze", None)
        try:
            if callable(freeze):
                snapshot = freeze()
                if isinstance(snapshot, dict):
                    ctx["platform_recording"] = snapshot
                    if snapshot.get("freeze_ms") is not None:
                        ctx["freeze_ms"] = int(snapshot["freeze_ms"])
                # Keep ctx["platform_recorder"]: _recording_collect() calls
                # finish() after the motion admission lock is released.
            else:
                # Compatibility for an older recorder object already in flight.
                ctx["platform_recording"] = recorder.stop()
                ctx.pop("platform_recorder", None)
                # The legacy stop() was blocking, so its writer is gone.  The
                # generation writer flag is published by _recording_collect
                # after it marks finalization, not in this transition.
                ctx["_legacy_recorder_stopped"] = True
        except Exception as exc:  # noqa: BLE001 - keep finalization observable
            ctx["platform_recording_error"] = (
                f"platform recording freeze: {type(exc).__name__}: {exc}")
            errors.append(ctx["platform_recording_error"])
    if ctx.get("package_dir"):
        _manifest_mark_finalizing(ctx["package_dir"], ctx["freeze_ms"])
    try:
        if ctx.get("platform_trajectory_id"):
            trajectory_replay.finish(ctx["task_id"], ctx["platform_trajectory_id"])
    except Exception as exc:
        errors.append(f"platform trajectory stop: {exc}")
    ctx["replay_freeze"] = {
        "source": "platform", "running": False,
        "stopped_at_unix_ms": ctx["freeze_ms"],
    }
    # Compatibility only: an older in-flight task may still carry a remote
    # vendor recording token.  Current platform-owned tasks never enter this
    # branch, so System 0 is not used as an application recorder.
    if ctx.get("recording_token"):
        def _stop_vendor_record():
            try:
                stub2, timeout2 = _context_stub(ctx, 45.0)
                stopped = stub2.StopRecord(
                    StopRecordRequest(
                        request_id=f"{ctx['task_id']}-record-stop",
                        recording_token=ctx["recording_token"],
                        wait_for_idle_timeout_s=20.0,
                    ),
                    timeout=timeout2,
                )
                ctx["vendor_stop"] = {
                    "ok": stopped.ok,
                    "bag_name": stopped.bag_name,
                    "compression_observed": stopped.compression_observed,
                    "record_failed_topics": list(stopped.record_failed_topics),
                    "recorder_error": stopped.recorder_error,
                    "status": stopped.status.status_name,
                }
            except Exception as exc:  # noqa: BLE001
                ctx["vendor_stop_error"] = (
                    f"vendor record stop: {type(exc).__name__}: {exc}")
        thread = threading.Thread(
            target=_stop_vendor_record,
            name=f"record-stop-{ctx['task_id']}",
            daemon=True,
        )
        thread.start()
        ctx["_vendor_stop_thread"] = thread
    if errors:
        ctx["freeze_errors"] = ctx.get("freeze_errors", []) + errors
    return ctx["freeze_ms"]



def _recording_attach_grounding(ctx, grounding_id):
    if not grounding_id:
        return
    source = _grounding_dir(grounding_id)
    target = os.path.join(ctx["package_dir"], "grounding")
    if ctx.get("recording_mode") == "log":
        os.makedirs(target, exist_ok=True)
        shutil.copy2(os.path.join(source, "manifest.json"), target)
    else:
        shutil.copytree(source, target)
    ctx["grounding_id"] = grounding_id
    manifest_path = os.path.join(ctx["package_dir"], "manifest.json")
    manifest = json_store.read_dict(manifest_path) or {}
    manifest["grounding_id"] = grounding_id
    _write_manifest(manifest_path, manifest)











def _link_or_copy_tree(source, target):
    """样本目录入包：同盘优先硬链接，跨盘/不支持时逐文件回落复制。

    2026-09-12 录制 I/O 收敛：样本目录此前一律 shutil.copytree 整份复制进包
    ——一次 2 分钟 run ≈ 3 758 个样本、900MB 读 + 900MB 写（外加 3 758 次
    目录创建 × 4 文件创建），只为让编码器随后把同一批字节再读一遍，而
    _strip_encoded_camera_jpegs 编码完成后又把包里的 JPEG 删掉。回放样本与
    包同在 /data/cerebellum 卷（同一文件系统）时，os.link 把 inode 借进包：
    零拷贝、零额外页缓存占用（编码器读的就是采样落盘的那一份），删包里的
    名字只减一个链接数，回放样本本体照旧。跨设备（EXDEV）/权限不支持时退回
    逐文件复制，语义与旧 copytree 等价。"""
    os.makedirs(target, exist_ok=True)
    for name in os.listdir(source):
        src = os.path.join(source, name)
        dst = os.path.join(target, name)
        if os.path.isdir(src):
            _link_or_copy_tree(src, dst)
            continue
        if os.path.lexists(dst):
            continue
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)


def _copy_task_frames(ctx, ended_ms, *, trajectory_source=None):
    """Copy replay samples into the package and return frame metadata.

    F4 (replay-alignment-audit.md)：每个样本条目附加三路相机头戳 + front JPEG
    指纹——构建回放时间轴时判定帧↔录制帧的精确绑定材料（watcher 事件的
    snap_ts/snap_md5 与之同域同源：同一个 Ros2CameraHub 缓存帧的同一份压缩
    字节）。sample.json 读不到/缺键时这些键置 0/缺省，绑定退最近邻。"""
    started = time.monotonic()
    frames_dir = os.path.join(ctx["package_dir"], "frames")
    start_ms = int(ctx["started_ms"]) - 1000
    end_ms = int(ended_ms) + 1000
    copied = []
    # sample_root 约定指向样本目录本身（<replay root>/samples，见 _recording_start）。
    # 兜底再试 root 本体：兼容把 replay_root 直接配成样本目录的部署。
    candidates = [ctx["sample_root"]]
    nested = os.path.join(ctx["sample_root"], "samples")
    if nested not in candidates:
        candidates.append(nested)
    entries = []
    sample_root = candidates[0]
    for candidate in candidates:
        try:
            listed = os.listdir(candidate)
        except OSError:
            continue
        if any(re.match(r"sample-(\d+)-\d+$", name) for name in listed):
            sample_root = candidate
            entries = listed
            break
    platform = ctx.get("platform_recording")
    committed = platform.get("committed_samples") if platform else None
    committed = set(committed) if committed is not None else None
    moved = False
    if (platform and platform.get("worker_stopped") is True and committed
            and committed == set(entries) and not os.path.exists(frames_dir)):
        try:
            os.rename(sample_root, frames_dir)
            moved = True
        except OSError:
            pass
    os.makedirs(frames_dir, exist_ok=True)
    trajectory = os.path.join(ctx["package_dir"], "measured_trajectory.jsonl")
    if os.path.isfile(trajectory) and os.path.getsize(trajectory) > 0:
        trajectory_source = None
    points = []
    for name in sorted(entries):
        match = re.match(r"sample-(\d+)-\d+$", name)
        if not match:
            continue
        timestamp = int(match.group(1))
        if (not ctx.get("device_recording") and
                not ctx.get("platform_recording") and
                not start_ms <= timestamp <= end_ms):
            continue
        source = os.path.join(sample_root, name)
        if platform:
            if committed is not None and name not in committed:
                continue
            # sample.json is the atomic commit marker for platform capture.
            # Keep partial image files in the capture directory for diagnosis.
            if not moved and not os.path.isfile(os.path.join(source, "sample.json")):
                continue
        target = os.path.join(frames_dir, name)
        try:
            if not moved:
                _link_or_copy_tree(source, target)
            document = json_store.read_dict(os.path.join(target, "sample.json")) or {}
            copied.append(_sample_frame_meta(target, timestamp, document=document))
            if trajectory_source:
                point = _measured_trajectory_point(document, timestamp, points, trajectory_source)
                if point is not None:
                    points.append(point)
        except (OSError, shutil.Error):
            continue
    if platform and platform.get('whep_receipt_file'):
        receipt = Path(sample_root).parent / str(platform['whep_receipt_file'])
        if receipt.is_file():
            target = Path(ctx['package_dir']) / receipt.name
            if not target.exists():
                try:
                    os.link(receipt, target)
                except OSError:
                    shutil.copy2(receipt, target)
    if points:
        temporary = trajectory + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            for point in points:
                handle.write(json.dumps(point, ensure_ascii=False, allow_nan=False) + "\n")
        os.replace(temporary, trajectory)
    if trajectory_source:
        ctx["measured_trajectory_points"] = len(points)
    ctx["frame_collection"] = {
        "strategy": "directory_rename" if moved else "link_or_copy",
        "samples": len(copied),
        "metadata_reads": len(copied),
        "trajectory_points": len(points),
        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
    }
    return copied


def _measured_trajectory_point(payload, timestamp, points, source):
    try:
        state = payload.get("state") or {}
        stamp = int(state.get("timestamp_unix_ms") or payload.get("timestamp_unix_ms") or timestamp)
        last_stamp = points[-1]["timestamp_unix_ms"] if points else 0
        left = state.get("left") or {}
        right = state.get("right") or {}
        left_pose = [float(value) for value in left.get("end_pose", [])[:7]]
        right_pose = [float(value) for value in right.get("end_pose", [])[:7]]
        if (stamp <= last_stamp or len(left_pose) != 7 or len(right_pose) != 7
                or not all(math.isfinite(value) for value in left_pose + right_pose)):
            return None
        return {
            "index": len(points),
            "timestamp_unix_ms": stamp,
            "left_pose": left_pose,
            "right_pose": right_pose,
            "left_gripper": float(left.get("gripper", 0.0)),
            "right_gripper": float(right.get("gripper", 0.0)),
            "source": source,
            **({"simulation_clock": payload["simulation_clock"]}
               if payload.get("simulation_clock") else {}),
        }
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None



def _sample_frame_meta(target, timestamp, *, document=None):
    """单个已拷贝样本目录 → state.json samples[] 条目（时间戳+绑定材料）。

    front_md5 = md5(base64(JPEG 字节))[:8]——与 watcher snap_md5 的计算口径
    一致（watcher 对 GetObs 回的 b64 串做 md5），字节相同即同一物理帧。

    例外：``pixel_source=whep_h264`` 的样本像素是 H.264 解码后重压的（见
    platform_recording._whep_frame_jpeg），与 watcher 的 gRPC 快照字节不同源，
    md5 永远不可能命中——此时**不**写 front_md5，绑定器直接走时刻档
    。共享模式同时保留 frame_id、clock_id 和 alignment；接收时间只能用于近似排序，不能声称曝光同步。"""
    entry = {"timestamp_unix_ms": timestamp,
             "path": f"frames/{os.path.basename(target)}"}
    meta_path = os.path.join(target, "sample.json")
    try:
        meta = document if document is not None else json_store.read_dict(meta_path)
        if not meta:
            return entry
        for key in ('simulation_clock', 'capture_id', 'applied_action', 'alignment'):
            if key in meta:
                entry[key] = meta[key]
        images = meta.get("images") or {}
        if any(isinstance(image, dict) and image.get("preview_deferred")
               for image in images.values()):
            entry["source_preview_pending"] = True
            if isinstance(meta.get("sequence"), int):
                entry["source_record_sequence"] = meta["sequence"]
        for cam in ("front", "left", "right"):
            image_meta = images.get(f"camera_{cam}") or {}
            for field in ("frame_id","clock_id"):
                if image_meta.get(field): entry[f"{cam}_{field}"]=image_meta[field]
            stamp = _int_or_zero(image_meta.get("timestamp_unix_ms"))
            if stamp:
                entry[f"{cam}_ts_unix_ms"] = stamp
            ts_source = image_meta.get("timestamp_source") or ""
            if ts_source:
                # 时间对齐原则：绑定材料的可信度随包落档（header=帧产生时刻 /
                # fallback=读取时刻顶替）——回放绑定器与复盘都能分辨。
                entry[f"{cam}_ts_source"] = ts_source
        if "state_samples" in meta: entry["state_samples"]=meta["state_samples"]
        if "alignment" in meta: entry["alignment"]=meta["alignment"]
        if "missing_cameras" in meta: entry["missing_cameras"]=meta["missing_cameras"]
        stored_md5 = str(meta.get("front_md5") or "")
        reencoded = str(meta.get("pixel_source") or "") in ("whep_h264", "shared_frame")
        if stored_md5:
            # 采样当刻由 ReplayStore._persist 算好的指纹（md5(base64(front
            # JPEG))[:8]，与 watcher snap_md5 同口径）：终局不再为哈希把
            # 3 758 张 front JPEG 从盘上重读一遍（实测每 run 520MB 复读）。
            entry["front_md5"] = stored_md5
        elif not reencoded:
            front_bytes = _read_file_bytes(
                os.path.join(target, "camera_front.jpg"))
            if front_bytes:
                entry["front_md5"] = hashlib.md5(
                    base64.b64encode(front_bytes)).hexdigest()[:8]
    except (OSError, ValueError):
        pass  # sample.json 缺失/损坏：目录时间戳仍在，绑定退最近邻档
    return entry


def _int_or_zero(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _read_file_bytes(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return b""


def _write_native_episode(package_dir, task_id, instruction, started_ms,
                          ended_ms, samples, videos):
    """Write the parser-facing, vendor-neutral episode description.

    ``rosbag-parse`` consumes ROS2 bags, while the platform already has a
    higher-fidelity synchronized source (ReplayStore).  Keeping the source
    timestamps, image metadata and full robot state in one small JSON index
    gives a future parser adapter an unambiguous input and lets downstream
    tooling consume native packages without pretending they are vendor bags.
    JPEG payloads remain in ``frames/`` only when video encoding could not
    consume them; normal packages keep MP4s plus this index and state metadata.

    Each ``frames[]`` row references its ``sample.json`` instead of copying it:
    a duplicated 2-minute run grew this index to 11 MB with nothing the sample
    files did not already say. State, per-camera stamps and the absolute clock
    live in exactly one place inside the package (``sample.json``), which is
    also what the replay frame menu and validators read.
    """
    frame_rows = []
    for sample in sorted(samples, key=lambda item: _int_or_zero(
            item.get("timestamp_unix_ms"))):
        row = {
            "timestamp_unix_ms": _int_or_zero(sample.get("timestamp_unix_ms")),
            "path": str(sample.get("path") or ""),
        }
        # 每样本的完整 state/images 已经在 frames/sample-<ts>-<seq>/sample.json
        # 里逐份落盘——episode 只引用不复写（2026-10-26 包体积）：此前每帧
        # 再抄一份 state（≈1.5 KB/帧），2 分钟 run 的 native_episode.json 长到
        # 11 MB，与 sample.json（8 MB）合计是全包最大的一块。回看帧面菜单与
        # validators 本就按 sample.json 读；标准 bag / 轨迹导出走 samples[]，
        # 不读 frames[] 的 state。
        row["sample"] = "sample.json"
        for key in ('simulation_clock', 'simulation_elapsed_ms', 'capture_id', 'simulation_segment_excluded'):
            if key in sample:
                row[key] = sample[key]
        frame_rows.append(row)
    payload = {
        "schema": "xr-native-episode",
        "schema_version": 1,
        "compatibility": {
            "rosbag_parse": "native-adapter-v1",
            "source_semantics": "ReplayStore synchronized observation/state",
        },
        "task_id": task_id,
        "instruction": instruction,
        "started_at_unix_ms": int(started_ms),
        "ended_at_unix_ms": int(ended_ms),
        **recording_clock.duration_fields(package_dir,
            max(0, int(ended_ms) - int(started_ms)) / 1000.0),
        "cameras": {
            camera: {
                "topic": {
                    "front": "/camera_head_front/color/image_raw/compressed",
                    "left": "/camera1/usb_cam1/image_raw/image_compressed",
                    "right": "/camera3/usb_cam3/image_raw/image_compressed",
                }[camera],
                "file": f"{camera}.mp4",
                **(videos.get(camera) or {}),
            }
            for camera in RECORD_CAMERA_NAMES
            if camera in videos
        },
        "action_topics": {
            "left": "/left_arm/state/end_pose",
            "right": "/right_arm/state/end_pose",
            "state_source": "robot_state.left/right",
        },
        "frames": frame_rows,
    }
    path = os.path.join(package_dir, "native_episode.json")
    _write_manifest(path, payload)
    return path


# 分段并行编码（2026-09-12 二段提速）：段太短时 x264 的 GOP/启动开销占比过高，
# 所以给每段一个帧数下限（2020 帧 / 9 段 ≈ 224 帧，远在限上）。
_MIN_CHUNK_FRAMES = 60
_CONCAT_TIMEOUT_S = 300.0
# 收尾进度文件：worker 每落一路写一次（原子替换），平台读 manifest 时把它并进
# videos —— 回看页在编码窗口内就能先播已就绪的那几路（见 _write_video_progress）。
_FINALIZE_PROGRESS_NAME = "_finalize_progress.json"


def _remove_quiet(path):
    """删中间文件；失败无声——收尾不该因为清不掉临时文件而失败。"""
    try:
        os.remove(path)
    except OSError:
        pass


_VIDEO_FPS_CAP = 120.0


def _measured_video_fps(ordered, *, limit):
    """视频帧率取样本的**实测**速率，而不是标称采样率（2026-09-11）。

    背景：采样链路退化时（现场实测 25.8Hz，标称 30Hz）原实现仍按 30fps 铺槽位，
    3605 个槽里只有 3097 个真帧，剩下 508 个（14%）是「重复上一帧」补出来的——
    视频里凭空多出 14% 的帧，按 30fps 播放会比真实时间**快** 14%，而 tar/bag 里
    的帧时刻是对的，两条轨就此对不上。

    现在按 (n−1)/真实时长 定帧率：健康 run 仍是相机帧率（~30fps），退化 run
    得到 25.8fps 的实时视频。摆位改成样本序号后（_encode_camera_video），fps
    只决定播放快慢——帧 i 的时刻 = t0 + i×1000/fps，前端 seek 公式
    （frame = (at_ms−t0)/1000×fps）照旧成立，不假设 30。

    `limit` 是**防荒谬值的上限，不是采样率**（2026-09 现场归因）：调用方传
    `_VIDEO_FPS_CAP`（120），不再传 `REPLAY_SAMPLE_HZ`——后者一被调低就会把
    mp4 一起写成低帧率、时长成倍拉长，而采样率与播放帧率本该无关。样本表退化
    到不足两拍/时长为零时退 30fps（相机标称），宁可给一个诚实的常数也不出
    NaN/0。"""
    ordered = ordered or []
    if len(ordered) < 2:
        return max(0.2, min(30.0, float(limit)))
    span_ms = (int(ordered[-1]["timestamp_unix_ms"])
               - int(ordered[0]["timestamp_unix_ms"]))
    if span_ms <= 0:
        return max(0.2, min(30.0, float(limit)))
    measured = (len(ordered) - 1) * 1000.0 / span_ms
    return max(0.2, min(float(limit), measured))


def _record_skip_ranges(ctx):
    """ctx → 剪集 [(start_ms, end_ms)]（升序合并序；非法条目剔除）。"""
    block = ctx.get("record_skip_windows")
    if not isinstance(block, dict):
        return []
    ranges = []
    for item in block.get("ranges") or []:
        if not isinstance(item, dict):
            continue
        s, e = item.get("start_ms"), item.get("end_ms")
        if isinstance(s, int) and isinstance(e, int) and e > s:
            ranges.append((s, e))
    ranges.sort()
    merged = []
    for start, end in ranges:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


# 视频时间轴验收容差：声明轴（index/vfr）必须与「源样本时刻经剪窗压缩后的
# 独立时间轴」在 1ms 内一致。单看 index PTS=fps 只能证明 CFR 自洽，不能证明
# 画面与 state/动作同刻；实际 run-e72307eec6f4（VFR 静默回退 CFR）就是这样
# 从验收里漏过去的。
_VIDEO_ALIGNMENT_TOLERANCE_MS = 1.0


def _finite_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _compressed_sample_pts(stamps, t0_ms, ranges):
    """源样本时刻 → 剪窗压缩后的播放轴（毫秒）；缺失/非法时刻记 None。"""
    if t0_ms is not None and _finite_number(t0_ms):
        anchor = float(t0_ms)
    else:
        anchor = next((float(stamp) for stamp in stamps
                       if _finite_number(stamp)), None)
    if anchor is None:
        return [None] * len(stamps)
    values = []
    for stamp in stamps:
        if not _finite_number(stamp):
            values.append(None)
            continue
        value = float(stamp) - anchor
        value -= sum(max(0.0, min(float(stamp), float(end)) -
                         max(anchor, float(start)))
                     for start, end in ranges)
        values.append(value if math.isfinite(value) else None)
    return values


def _declared_video_pts(meta, stamps, t0_ms, ranges):
    """manifest 声明的播放轴 → 毫秒；index 轴用 fps，VFR 用源样本轴。"""
    placement = str(meta.get("placement") or "")
    axis = str(meta.get("time_axis") or "")
    if placement == "index":
        fps = meta.get("fps")
        if not _finite_number(fps) or float(fps) <= 0:
            return None
        return [index * 1000.0 / float(fps) for index in range(len(stamps))]
    if placement == "vfr":
        if axis == "compressed":
            return _compressed_sample_pts(stamps, t0_ms, ranges)
        # 旧 VFR 包没有 time_axis：保留墙钟轴，不二次压缩（与时间线构建器一致）。
        anchor = t0_ms if _finite_number(t0_ms) else next(
            (stamp for stamp in stamps if _finite_number(stamp)), None)
        if anchor is None:
            return None
        return [(float(stamp) - float(anchor)) if _finite_number(stamp) else None
                for stamp in stamps]
    return None


def _video_alignment_report(videos, ranges, *, tolerance_ms=None):
    """声明视频轴 vs 独立压缩样本轴的静态对账（不解码，finalize 前置闸）。

    返回 {checked, ok, tolerance_ms, max_error_ms, cameras, failures}。
    ``checked=False`` 表示老包/桩没有 frame_sample_ms，静态对账无从谈起；此时
    不阻断收尾（解码级验收仍由 audit_video_timeline.py 负责），但也绝不伪报 ok。
    只要有一路可对账，任何一路超差都令 ok=False，调用方据此把包标 error。
    """
    tolerance = (float(tolerance_ms) if _finite_number(tolerance_ms) and
                 float(tolerance_ms) > 0 else _VIDEO_ALIGNMENT_TOLERANCE_MS)
    cameras = {}
    failures = []
    for camera in RECORD_CAMERA_NAMES:
        meta = (videos or {}).get(camera)
        if not isinstance(meta, dict):
            continue
        frames = meta.get("frames")
        try:
            frames = int(frames or 0)
        except (TypeError, ValueError):
            frames = 0
        stamps = meta.get("frame_sample_ms")
        entry = {
            "frames": frames,
            "declared_axis": (str(meta.get("placement") or "index")
                              if not meta.get("time_axis")
                              else str(meta.get("time_axis"))),
            "sample_axis": "compressed_sample",
            "checked": False,
            "ok": None,
            "max_error_ms": None,
            "mean_error_ms": None,
            "uncheckable_frames": 0,
        }
        if meta.get('time_axis') == 'simulation':
            points, steps = meta.get('frame_presentation_ms') or [], meta.get('frame_physics_steps') or []
            dt, origin = meta.get('physics_dt_s'), meta.get('simulation_origin_s')
            errors = ([abs(float(at)-(float(step)*float(dt)-float(origin))*1000)
                for at, step in zip(points, steps)]
                if _finite_number(dt) and _finite_number(origin) else [])
            ok = bool(frames and len(errors)==len(points)==len(steps)==frames
                      and all(math.isfinite(e) for e in errors) and max(errors)<=tolerance)
            entry.update(checked=True, ok=ok, sample_axis='native_physics_step',
                         max_error_ms=max(errors) if errors else None)
            if not ok:
                failures.append(camera)
            cameras[camera] = entry
            continue
        if isinstance(meta.get("vfr_fallback"), dict):
            entry["vfr_fallback"] = meta["vfr_fallback"]
        if not isinstance(stamps, list) or frames < 2 or len(stamps) < frames:
            entry["reason"] = "frame_sample_ms missing/incomplete"
            cameras[camera] = entry
            continue
        stamps = stamps[:frames]
        declared = _declared_video_pts(meta, stamps, meta.get("t0_unix_ms"),
                                       ranges)
        expected = _compressed_sample_pts(stamps, meta.get("t0_unix_ms"),
                                          ranges)
        if declared is None:
            entry["reason"] = "declared video axis missing"
            cameras[camera] = entry
            continue
        errors = []
        uncheckable = 0
        for actual, want in zip(declared, expected):
            if not (_finite_number(actual) and _finite_number(want)):
                uncheckable += 1
                continue
            errors.append(abs(float(actual) - float(want)))
        entry.update({
            "checked": True,
            "uncheckable_frames": uncheckable,
            "max_error_ms": max(errors) if errors else None,
            "mean_error_ms": (sum(errors) / len(errors)) if errors else None,
        })
        entry["ok"] = bool(
            errors and len(errors) == frames and uncheckable == 0
            and max(errors) <= tolerance)
        if not entry["ok"]:
            failures.append(camera)
        cameras[camera] = entry
    checked = any(entry.get("checked") for entry in cameras.values())
    max_error = max((entry.get("max_error_ms") or 0.0 for entry in cameras.values()
                     if entry.get("checked")), default=None)
    return {
        "schema": "cerebellum-video-alignment-v1",
        "checked": checked,
        "ok": (not failures) if checked else None,
        "tolerance_ms": tolerance,
        "max_error_ms": max_error,
        "sample_axis": "compressed_sample",
        "cameras": cameras,
        "failures": failures,
    }



def _video_samples_plan(samples, ranges):
    """剪集 → (视频样本表, 段内实测 fps or None)。

    丢帧 = 头戳落入任一剪集段的样本。fps 必须在**保留段内**实测：拿剪后
    样本表的整体跨度测帧率会把剪掉的空窗也算进时长，视频变慢动作（剪
    10s 空窗就慢 10s 的价）。段 = 相邻两个保留样本之间不与任何剪集相交
    的最大连续链；帧率 = Σ(段样本数−1)/Σ段时长。退化形态：
    - 剪集吞掉全部样本 → ([], None)：视频面没有可编码内容；原始
      samples/state.json/native_episode/标准 bag 仍由调用方照常保留；
    - 只剩单帧/段内不足两拍 → fps None（_measured_video_fps 给诚实常数）。
    """
    ordered = sorted(samples or [], key=lambda s: int(s["timestamp_unix_ms"]))
    if not ranges or len(ordered) < 2:
        return ordered, None
    ends = [e for _s, e in ranges]

    def _in_ranges(ts):
        i = bisect.bisect_right(ends, ts)
        return i < len(ranges) and ranges[i][0] <= ts

    kept = [s for s in ordered
            if not _in_ranges(int(s["timestamp_unix_ms"]))]
    if not kept:
        return [], None
    if len(kept) == 1:
        return kept, None
    span_ms = 0
    span_frames = 0
    for prev, nxt in zip(kept, kept[1:]):
        t_prev = int(prev["timestamp_unix_ms"])
        t_next = int(nxt["timestamp_unix_ms"])
        crossed = any(t_prev < e and t_next > s for s, e in ranges)
        if not crossed:
            span_ms += t_next - t_prev
            span_frames += 1
    if span_ms <= 0 or span_frames <= 0:
        return kept, None
    fps = span_frames * 1000.0 / span_ms
    return kept, max(0.2, min(float(_VIDEO_FPS_CAP), fps))



def _apply_video_skip(samples, ctx):
    """record_skip 剪集 → 编码用 (样本表, fps or None)。

    剪集吞掉全部样本时返回空视频样本表；不能回退全录，否则「跳过空窗」
    会把恰好覆盖整段录制的暂停/等待重新写回视频。

    帧数对账就地落 ctx["record_skip_frames"]（manifest 消费；全关不记账）。
    子进程与内联兜底两条编码路径共用本归口，剪法只此一份。"""
    native = native_simulation_video.plan(samples, ctx)
    if native is not None:
        return native
    ranges = _record_skip_ranges(ctx)
    if not ranges:
        return samples, None
    video_samples, video_fps = _video_samples_plan(samples, ranges)
    if video_samples == []:
        # 空视频是有效结果：数据面仍使用完整 samples，只有 MP4 不产出。
        ctx["record_skip_frames"] = {"kept": 0,
                                     "dropped": len(samples),
                                     "fps": None, "empty": True}
        return [], None
    ctx["record_skip_frames"] = {"kept": len(video_samples),
                                 "dropped": len(samples) - len(video_samples),
                                 "fps": video_fps}
    anchor = int(video_samples[0]["timestamp_unix_ms"])
    # Keep source timestamps untouched; only the media presentation axis is cut.
    video_samples = [dict(sample, video_pts_ms=int(sample["timestamp_unix_ms"])-anchor-
        sum(max(0, min(int(sample["timestamp_unix_ms"]), end)-max(anchor, start))
            for start, end in ranges)) for sample in video_samples]
    return video_samples, video_fps



def _record_skip_manifest_block(ctx):
    """manifest.video.skip 记账块（恒全量键；四类全关 → 空 = 不出现 skip 键）。

    flags = 录制时的四类开关；windows = 分类台账（与开关无关恒全量推导）；
    ranges = 实际进剪集的合并段（时间线/前端压缩映射的唯一真值）；帧数对账
    由编码归口（_apply_video_skip）落 ctx["record_skip_frames"]。"""
    windows = ctx.get("record_skip_windows")
    flags = replay_timeline.normalize_record_skip_flags(
        (windows or {}).get("flags") or ctx.get("record_skip"))
    if not any(flags.values()):
        return {}
    frames = ctx.get("record_skip_frames") or {}
    return {"skip": {
        "flags": flags,
        "source": (windows or {}).get("source") or "post_hoc",
        "windows": (windows or {}).get("windows") or {},
        "ranges": (windows or {}).get("ranges") or [],
        "kept_frames": frames.get("kept"),
        "dropped_frames": frames.get("dropped"),
        "video_fps": frames.get("fps"),
        **({"note": "剪集吞掉全部样本，已回退全录"}
           if frames.get("ineffective") else {}),
    }}



def _compute_record_skip_windows(ctx, ended_ms, stop_errors):
    """Harvest-time skip ledger/ranges, preserving all existing skip classes.

    Action-gate recordings already omit unproven Action-wait frames before the
    writer.  The gate's removed ranges are still required for presentation
    compression, and the other skip classes (pause/replay/reason) must keep
    their historical post-hoc video trimming and full audit ledger.  All ranges
    here are source wall-clock milliseconds; the writer never re-applies a
    second coordinate system.
    """
    flags = replay_timeline.normalize_record_skip_flags(ctx.get("record_skip"))
    empty_windows = {kind: [] for kind in replay_timeline.RECORD_SKIP_KINDS}
    empty = {"flags": flags, "windows": empty_windows, "ranges": []}
    if not any(flags.values()):
        return empty
    action = ctx.get("action_execution")
    has_action = isinstance(action, dict)
    task_id = ctx["task_id"]
    package_dir = ctx["package_dir"]
    inputs = {}
    load_error = ""
    try:
        inputs = {
            "run_meta": json_store.read_dict(_run_file(task_id, "run.json")) or {},
            "takeover_events": _read_jsonl_events(
                _run_file(task_id, "takeover.jsonl"),
                os.path.join(package_dir, "takeover.jsonl")),
            "watcher_events": _read_jsonl_events(
                _run_file(task_id, "watcher.log"),
                os.path.join(package_dir, "watcher.log")),
            "vla_events": _read_jsonl_events(
                _run_file(task_id, "vla.log"),
                os.path.join(package_dir, "vla.log")),
            "input_events": _read_jsonl_events(
                _run_file(task_id, "events.jsonl"),
                os.path.join(package_dir, "events.jsonl")),
            "command_trajectory": _read_jsonl_events(
                os.path.join(package_dir, "trajectory.jsonl")),
            "takeover_trajectory": _read_jsonl_events(
                _run_file(task_id, "takeover_trajectory.jsonl"),
                os.path.join(package_dir, "takeover_trajectory.jsonl")),
        }
    except Exception as exc:  # noqa: BLE001 - action ranges still usable
        load_error = f"{type(exc).__name__}: {exc}"
        stop_errors.append(f"record skip windows: {load_error}")
    # Derive every non-Action class with the canonical builder.  vla_wait is
    # disabled here because the writer gate owns that class; its full ledger is
    # replaced below with the actual removed ranges.  Other classes stay full
    # regardless of their switches, preserving the old audit contract.
    build_flags = dict(flags)
    if has_action:
        build_flags["vla_wait"] = False
    try:
        base = replay_timeline.build_record_skip_windows(
            build_flags,
            run_meta=inputs.get("run_meta", {}),
            started_ms=int(ctx.get("started_ms") or 0),
            ended_ms=int(ended_ms or 0),
            takeover_events=inputs.get("takeover_events", []),
            watcher_events=inputs.get("watcher_events", []),
            vla_events=inputs.get("vla_events", []),
            input_events=inputs.get("input_events", []),
            command_trajectory=inputs.get("command_trajectory", []),
            takeover_trajectory=inputs.get("takeover_trajectory", []))
    except Exception as exc:  # noqa: BLE001 - one class failure is not a cut
        load_error = load_error or f"{type(exc).__name__}: {exc}"
        stop_errors.append(f"record skip windows: {type(exc).__name__}: {exc}")
        base = {"flags": build_flags, "windows": empty_windows, "ranges": []}
    windows = base.get("windows") or empty_windows
    if has_action:
        timeline = action.get("output_timeline") or {}
        mapped = isinstance(timeline.get("removed_ranges"), list)
        removed = list(timeline.get("removed_ranges") or []) if mapped else []
        windows = dict(windows)
        windows["vla_wait"] = removed
        ranges = list(base.get("ranges") or [])
        if flags["vla_wait"]:
            kinded = []
            for item in ranges:
                start = int(item.get("start_ms"))
                end = int(item.get("end_ms"))
                for kind in item.get("kinds") or []:
                    kinded.append((kind, start, end))
            for item in removed:
                kinded.append(("vla_wait", int(item["start_ms"]),
                               int(item["end_ms"])))
            ranges = replay_timeline._merge_windows_with_kinds(kinded)
        result = {
            "flags": flags,
            "windows": windows,
            "ranges": ranges,
            "source": "action_gate",
            "action_gate": {
                "mapped": mapped,
                "unknown": not mapped,
                "evidence_kind": action.get("evidence_kind"),
                "time_basis": action.get("time_basis"),
                "physical": False,
                "degraded": action.get("degraded"),
                "truncated": action.get("truncated"),
                "load_error": load_error,
            },
        }
        if load_error:
            result["error"] = load_error
        return result
    base["flags"] = flags
    if load_error:
        base["error"] = load_error
    return base



def _make_recording_videos(package_dir, samples, *, parallel=False, chunks=0,
                           fps_override=None):
    """Encode MP4s from copied JPEG samples using the bundled OpenCV runtime.

    摆位 = **样本序号**（2026-09-12）：帧 i 就是第 i 个样本，一个不多一个
    不少。mp4 里「帧 i 的视频秒 = i / fps」（恒定帧率容器），前端 (at_ms −
    video_t0)/1000 × fps 的 seek 公式照旧成立；样本的真实头戳留在
    state.json / tar / bag 里（训练数据的面），mp4 只是给人看的连续面。

    为什么不再按时刻铺槽：槽公式要求相机头戳等距，而实测头戳带着主机负载
    引起的相位游走（局部速率 28.8–30.0Hz），于是空槽补位（画面停一拍，用户
    报的「视频有一段不动」）与同槽丢帧同时发生——一份健康 run 里 87/1533
    帧（5.7%）是补出来的。改用序号摆位并与采样侧的「主相机帧沿去重」配套
    后，样本数 = 相机帧数、帧数 = 样本数，补位只剩「JPEG 真解不开」这一种
    情况（placeholder_frames 记账，健康 run 恒 0）。

    fps 由 _measured_video_fps 按样本实测速率给出（2026-09-11）：健康 run 就是
    相机帧率（~30fps）；采样链路退化时按实测速率出实时视频，而不是硬按 30fps
    铺槽位、把洞用重复帧填掉（那会让视频比真实时间快）。

    parallel=True（2026-09-12 提速）：三路各一个线程并行编（见
    _encode_cameras_parallel）。只在拿到空闲窗的资源档下开——那时编码本来就只能
    吃真空闲的核，串行三路是白等；门外（有活动 run）仍串行 + 绑单核。

    chunks>1（2026-09-12 二段提速）：每路再按帧序切成 chunks 段并行编，段成后
    concat 回单文件。实测每帧成本 = JPEG 解码 4.8ms + x264 5.7ms 的**串行链**
    （95 fps），加线程数没用；要再快只能把一条链拆成多条（见 _encode_cameras_parallel）。
    """
    try:
        import cv2
    except Exception as exc:
        return {"error": f"OpenCV unavailable: {exc}"}
    ordered = sorted(samples, key=lambda s: int(s["timestamp_unix_ms"]))
    # 剪集包（record_skip）：fps 必须在保留段内实测——父进程按段算好下发
    # （拿剪后样本表直接测会把剪掉的空窗跨度算进时长，视频变慢动作）。
    fps = None
    if fps_override is not None:
        try:
            fps = float(fps_override)
        except (TypeError, ValueError):
            fps = None
        if fps is not None and not (0.2 <= fps <= _VIDEO_FPS_CAP):
            fps = None
    if fps is None:
        fps = _measured_video_fps(ordered, limit=_VIDEO_FPS_CAP)
    videos = {}
    if not ordered:
        return videos
    t0_ms = int(ordered[0]["timestamp_unix_ms"])
    # 逐帧源时刻（每帧 ROS header 绝对时间）：与 ordered 逐位对齐，编码后并进
    # 每路 videos 账（frame_time_ms），供下游与 state/动作按绝对时间对齐。
    frame_stamps = _read_camera_frame_stamps(package_dir, ordered)
    # VFR 编码不分段：逐帧时长需要整条清单，切段后 concat 的时长语义会变；
    # 因此 VFR 开启时并行仍按「三路各一条链」跑（不切 chunks）。
    planned_chunks = 1 if (_use_vfr_videos() or any(s.get('video_time_axis') == 'simulation'
                        for s in ordered)) else _plan_chunks(chunks, len(ordered))
    diagnostics = {camera: {} for camera in RECORD_CAMERA_NAMES}
    if parallel and len(RECORD_CAMERA_NAMES) > 1:
        return _encode_cameras_parallel(
            package_dir, ordered, fps, t0_ms,
            chunks=planned_chunks, frame_stamps=frame_stamps,
            diagnostics=diagnostics)
    for camera in RECORD_CAMERA_NAMES:
        encoded = _encode_one_camera_video(
            package_dir, camera, ordered, fps, t0_ms,
            frame_stamps=(frame_stamps or {}).get(camera),
            diagnostics=diagnostics[camera])
        if encoded:
            videos[camera] = encoded
            # 逐路落进度：门外串行档也让回看页先接上已就绪的那路。
            _write_video_progress(package_dir, fps, t0_ms, {camera: encoded})
    return videos


def _plan_chunks(chunks, total):
    """实际切几段：<=1 表示不切；再按帧数设下限，别切出一堆空段。"""
    try:
        wanted = int(chunks or 0)
    except (TypeError, ValueError):
        wanted = 0
    if wanted <= 1 or total <= 1:
        return 1
    return max(1, min(wanted, -(-total // _MIN_CHUNK_FRAMES)))


def _chunk_spans(total, chunks):
    """把 [0,total) 按帧均匀切 chunks 段（闭开区间）。"""
    if chunks <= 1 or total <= 0:
        return [(0, total)]
    size = -(-total // chunks)
    return [(start, min(total, start + size))
            for start in range(0, total, size)]


def _merge_chunk_meta(results):
    """分段账并回整路账：帧号是**全局序号**（段首帧号 = start），所以末段的
    frames 就是总帧数；槽竞争/占位计数各段相加。"""
    first, last = results[0], results[-1]
    source_frames = {}
    for item in results:
        for stamp, frame in item.get("source_frames", {}).items():
            source_frames.setdefault(stamp, frame)
    # 逐帧时刻账按段首尾相接并回（段 i 的末帧号就是段 i+1 的首帧号，闭开区间）。
    frame_time_ms, frame_sample_ms = [], []
    for item in results:
        frame_time_ms.extend(item.get("frame_time_ms") or [])
        frame_sample_ms.extend(item.get("frame_sample_ms") or [])
    return {
        "source_frames": source_frames,
        "frames": int(last.get("frames") or 0),
        "width": first.get("width"),
        "height": first.get("height"),
        "fps": first.get("fps"),
        "t0_unix_ms": first.get("t0_unix_ms"),
        "placement": first.get("placement"),
        "slot_collisions": sum(
            int(item.get("slot_collisions") or 0) for item in results),
        "placeholder_frames": sum(
            int(item.get("placeholder_frames") or 0) for item in results),
        **({"frame_time_ms": frame_time_ms,
            "frame_sample_ms": frame_sample_ms,
            "frame_time_tolerance_ms": first.get("frame_time_tolerance_ms")}
           if frame_time_ms or frame_sample_ms else {}),
    }


def _concat_chunk_videos(package_dir, camera, chunk_paths, output):
    """分段 mp4 → 单文件（流拷贝，不重编）：失败返回 False，调用方退回整段重编。

    段与段之间编码参数逐字相同（同一份 cv2 writer 参数），所以 concat demuxer
    的 -c copy 是安全的；-movflags +faststart 让 moov 前置，浏览器起播更快。"""
    list_path = os.path.join(package_dir, f".{camera}.chunks.txt")
    try:
        with open(list_path, "w", encoding="utf-8") as handle:
            for path in chunk_paths:
                handle.write(f"file '{os.path.basename(path)}'\n")
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "concat", "-safe", "0", "-i", list_path,
             "-c", "copy", "-movflags", "+faststart", output],
            check=True, timeout=_CONCAT_TIMEOUT_S,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:  # noqa: BLE001 - 缺 ffmpeg/编码器不认/文件坏：退回重编
        return False
    finally:
        try:
            os.remove(list_path)
        except OSError:
            pass
    return os.path.exists(output) and os.path.getsize(output) > 0


def _write_video_progress(package_dir, fps, t0_ms, cameras):
    """收尾进度（原子替换）：已就绪的相机 → 回看页在编码窗口内就能先播。

    worker 每落一路写一次；平台读 manifest 时并进 manifest.videos（见
    _recording_manifest），回看页现有「manifest 带视频就整段重载」的逻辑因此
    不用改一行。写到一半的 JSON 不能被读方看见，所以 tmp + os.replace。"""
    path = os.path.join(package_dir, _FINALIZE_PROGRESS_NAME)
    previous = json_store.read_dict(path) or {}
    merged = dict(previous.get("cameras") or {})
    for camera, meta in (cameras or {}).items():
        if isinstance(meta, dict):
            merged[camera] = meta
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"fps": fps, "t0_unix_ms": t0_ms, "cameras": merged},
                      handle, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def _encode_cameras_parallel(package_dir, ordered, fps, t0_ms, *, chunks=1,
                             frame_stamps=None, diagnostics=None):
    """三路并行编码；chunks>1 时每路再按帧序切段并行，段成后 concat 回单文件。

    现场（run-fafc5b03c71d，2020 样本 / 72s 任务）：三路串行编了 285s。三路并行
    后仍只有 3 条链在跑——实测单条链 = JPEG 解码 4.8ms + x264 5.7ms 的串行
    （95 fps），加 x264 线程数几乎没用（1/2/4 线程差在噪声内）。真正的瓶颈是
    **链条数**：6060 帧 × 10.5ms = 63.6 CPU 秒，11 颗核只用了 3 颗。
    所以每路再切段：chunks=3 时 9 条链，墙钟按核数摊平。

    段边界靠「上一段末帧」对齐（原逻辑把两帧之间的空槽记在后一帧这一侧），见
    _encode_camera_video 的 span 处理；任一段缺失或 concat 失败 → 该路退回整段
    单链重编（正确性优先于速度）。

    分段是**重编码**：每段各自起 GOP、各自做码率控制，所以产物与整段单编不是
    逐位相同——实测帧数/时长/锚点完全一致，逐帧像素差 MAD<1.2/255（亚感知），
    段边界多一个关键帧（seek 反而更准）。真实提速取决于机器空载程度：本机
    SCHED_IDLE + 开着浏览器时实测 +16%（600 帧 5.25s→4.53s），空载时更高。

    门外（有活动 run）走串行分支，本函数不会被调用。单段抛异常照抛——与串行
    路径同一语义，父进程照样回退内联兜底。"""
    from concurrent.futures import ThreadPoolExecutor

    videos: dict[str, Any] = {}
    if chunks <= 1:
        with ThreadPoolExecutor(
            max_workers=len(RECORD_CAMERA_NAMES),
            thread_name_prefix="encode",
        ) as pool:
            futures = {
                pool.submit(
                    _encode_one_camera_video, package_dir, camera, ordered, fps,
                    t0_ms, frame_stamps=(frame_stamps or {}).get(camera),
                    diagnostics=(diagnostics or {}).get(camera),
                ): camera
                for camera in RECORD_CAMERA_NAMES
            }
            for future, camera in futures.items():
                encoded = future.result()
                if encoded:
                    videos[camera] = encoded
                    _write_video_progress(
                        package_dir, fps, t0_ms, {camera: encoded})
        return videos

    jobs = []
    for camera in RECORD_CAMERA_NAMES:
        for index, span in enumerate(_chunk_spans(len(ordered), chunks)):
            jobs.append((
                camera,
                index,
                span,
                os.path.join(package_dir, f".{camera}.chunk{index:03d}.mp4"),
            ))
    parts: dict[str, list] = {}
    with ThreadPoolExecutor(
        max_workers=len(jobs), thread_name_prefix="encode",
    ) as pool:
        futures = {
            pool.submit(
                _encode_camera_video, package_dir, camera, ordered, fps, t0_ms,
                span=span, output=output,
                frame_stamps=(frame_stamps or {}).get(camera),
            ): (camera, index, output)
            for camera, index, span, output in jobs
        }
        for future, (camera, index, output) in futures.items():
            encoded = future.result()
            if encoded:
                parts.setdefault(camera, []).append((index, encoded, output))

    for camera in RECORD_CAMERA_NAMES:
        owned = sorted(parts.get(camera) or [], key=lambda item: item[0])
        final = os.path.join(package_dir, f"{camera}.mp4")
        complete = (
            len(owned) == chunks
            and [item[0] for item in owned] == list(range(chunks))
        )
        if complete and _concat_chunk_videos(
                package_dir, camera, [item[2] for item in owned], final):
            merged = _merge_chunk_meta([item[1] for item in owned])
            merged["url_name"] = f"{camera}.mp4"
            videos[camera] = merged
        else:
            # 段不齐/concat 不可用：丢掉段文件，整段单链重编（宁可慢，不可缺）。
            for _, _, path in owned:
                _remove_quiet(path)
            encoded = _encode_one_camera_video(
                package_dir, camera, ordered, fps, t0_ms,
                frame_stamps=(frame_stamps or {}).get(camera),
                diagnostics=(diagnostics or {}).get(camera))
            if encoded:
                videos[camera] = encoded
        for _, _, path in owned:
            _remove_quiet(path)
        if camera in videos:
            _write_video_progress(
                package_dir, fps, t0_ms, {camera: videos[camera]})
    return videos


class _FrameStamps(list):
    """逐帧源时刻表：``list`` 语义（与 ordered 逐位对齐）+ 分段 ``resolve``。

    分段并行编码时每段只要自己那一截；``resolve(start, end)`` 返回该段的
    时刻行（header 时刻缺失记 None）。继承 list 是为了让「整表 / 单表」两种
    用法都自然（索引、切片、len 照常）。"""

    def __init__(self, rows=None, source_keys=None):
        super().__init__(rows or [])
        self.source_keys = source_keys

    def resolve(self, start, end):
        start = max(0, int(start))
        end = min(len(self), int(end))
        return [self[index] if index < len(self) else None
                for index in range(start, end)]


def _read_camera_frame_stamps(package_dir, ordered):
    """{camera: _FrameStamps}，与 ``ordered`` 逐位对齐。

    2026-10-26 帧↔动作对齐：mp4 是 CFR（帧 i ≡ 样本 i，时刻 = t0 + i/fps），
    这是构造出来的时间轴；相机自己报的时刻（每帧 ROS header）此前只存在
    ``source_frames``（头戳 → 帧号）里。两边都在的就是那个**对齐键**：

    - ``frame_time_ms[i]``：帧 i 的相机 header 时刻（绝对 unix ms）；
    - ``frame_time_tolerance_ms``：帧 i ↔ 样本 i 的配对容差。

    为什么不直接改 mp4 为 VFR：编解码/浏览器 seek/回放页帧号换算都依赖 CFR，
    而数据面的唯一对齐本来就不需要视频时间轴——有逐帧绝对时刻，任何下游都能
    自己插值/取最近帧。所以 mp4 照旧，把真时刻**记全**。
    解不开的帧照样有时刻（时间与像素无关），所以恒与帧序一一对应。

    两个"真时刻"来源同权：gRPC 观测帧的 ``header``（相机 ROS header）与
    WHEP 帧的 ``whep_abs_capture_time``（MediaMTX useAbsoluteTimestamp 从同一个
    header 推出的绝对 UTC）。WHEP 包因此与 gRPC 包共用同一套 frame_time_ms
    契约，回放/对齐自检不需要分支。"""
    stamps: dict[str, list] = {camera: [] for camera in RECORD_CAMERA_NAMES}
    source_keys: dict[str, list] = {camera: [] for camera in RECORD_CAMERA_NAMES}
    # X2Real's native camera capture completes render/sensor acquisition on
    # the SDK owner thread and stamps that source measurement, not receipt time.
    real_sources = ("header", "whep_abs_capture_time", "native_render_sensor_read_completed")
    for sample in ordered:
        document = json_store.read_dict(
            os.path.join(package_dir, sample["path"], "sample.json")) or {}
        images = document.get("images") or {}
        for camera in RECORD_CAMERA_NAMES:
            image = images.get("camera_" + camera) or {}
            value = image.get("timestamp_unix_ms")
            source_keys[camera].append(_source_frame_keys(image))
            if image.get("timestamp_source") in real_sources and isinstance(
                    value, (int, float)) and value > 0:
                stamps[camera].append(int(value))
            else:
                # 非真时刻（fallback/读时刻顶替）不是帧产生时刻，
                # 记 None 让下游退回样本时刻，而不是当成真时刻用。
                stamps[camera].append(None)
    return {camera: _FrameStamps(rows, source_keys[camera]) for camera, rows in stamps.items()}


def _jpeg_bytes(path):
    """读一帧 JPEG 的**原始字节**（不解码）；缺文件/坏 SOI 返回 None。"""
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return None
    return data


def _frame_time_block(ordered, span, t0_ms, fps, frame_stamps):
    """每帧绝对时刻账（帧 ↔ 动作等信号的唯一对齐键；见 _read_camera_frame_stamps）。

    两条时间都在这里，谁都不用猜：

    - ``frame_time_ms[i]``：mp4 第 i 帧的**相机 header 时刻**（源真值）；
    - ``frame_sample_ms[i]``：mp4 第 i 帧对应的样本时刻（state/动作同刻）；
    - ``t0_unix_ms``/``fps``：CFR 播放轴（帧 i 播放于 t0 + i/fps）。

    两者之差 = 「采到这一帧」到「相机产生这一帧」的链路延迟（实测中位 38ms），
    不是误差，是两个不同的物理事件。下游按动作时刻 a 取帧，用
    ``frame_sample_ms`` 找最近项即可，不需要知道 fps 或采样抖动。
    header 时刻缺失（fallback/读取顶替）的帧记 null，回退 ``frame_sample_ms``。"""
    start, end = span or (0, len(ordered))
    window = ordered[start:end]
    stamps = frame_stamps if isinstance(frame_stamps, (list, tuple)) else []
    resolve = getattr(frame_stamps, "resolve", None)
    if callable(resolve):
        # 分段编码：段只需自己那一截，整表对长 run 是白搬。
        frame_time_ms = resolve(start, end)
    else:
        frame_time_ms = []
        for offset in range(len(window)):
            global_index = start + offset
            stamp = stamps[global_index] if global_index < len(stamps) else None
            frame_time_ms.append(int(stamp) if isinstance(stamp, (int, float))
                                 and stamp > 0 else None)
    return {
        "frame_time_ms": list(frame_time_ms),
        "frame_sample_ms": [int(sample["timestamp_unix_ms"]) for sample in window],
        # 下游配对容差：帧与样本相差多少算「同一拍」。取一个标称周期，
        # 采样抖动（实测 p95 ≈ 165ms）由 frame_sample_ms 本身吸收。
        "frame_time_tolerance_ms": int(round(1000.0 / float(fps or 30.0))),
    }


def _source_frame_keys(image):
    stamp = image.get("timestamp_unix_ms")
    timestamp_key = None
    if (not isinstance(stamp, bool) and isinstance(stamp, (int, float))
            and math.isfinite(stamp) and stamp > 0):
        timestamp_key = str(int(stamp))
    # VFR 时间戳可重复（同毫秒两帧），timestamp 键只能当老的近邻索引，
    # 不能证明像素身份。frame_id 是相机侧唯一 ID，单独用 ``id:`` 前缀记账：
    # 仍在原 source_frames 映射里（旧消费者只做合并/透传），不新增映射字段。
    frame_id = image.get("frame_id")
    id_key = "id:" + frame_id if isinstance(frame_id, str) and frame_id.strip() else None
    return timestamp_key, id_key


def _index_source_frame(index, package_dir, sample, camera, frame, frame_stamps,
                        *, sample_index=None):
    keys = getattr(frame_stamps, "source_keys", None)
    if keys is None:
        metadata = json_store.read_dict(
            os.path.join(package_dir, sample["path"], "sample.json")) or {}
        keys_for_frame = _source_frame_keys((metadata.get("images") or {}).get("camera_" + camera) or {})
    else:
        keys_for_frame = keys[frame if sample_index is None else sample_index]
    for key in keys_for_frame:
        if key is not None:
            index.setdefault(key, frame)


def _encode_camera_video_ffmpeg(package_dir, camera, ordered, fps, t0_ms, *,
                                span=None, output=None, frame_stamps=None):
    """单遍 ffmpeg mjpeg→libx264（借鉴厂商 repack 的 encode_jpeg_stream_to_h264）。

    省掉逐帧路径的两次重活：不再把每张 JPEG 解成 BGR 大数组、也不再把 BGR 重喂
    给编码器——JPEG 字节直接管道进 ffmpeg 的 mjpeg 解复用器，解码与 x264 编码都
    在 ffmpeg 原生线程里完成（厂商 repack 的既定做法）。

    语义与 cv2 路径逐项对齐：帧号 = 样本序号、frames = 段末帧号、解不开的帧用
    上一帧顶位（计入 placeholder_frames）。只有「整段一个像素都没有」才放弃，
    回落 cv2 路径（那一路本来就要造黑帧）。ffmpeg 缺失/失败一律返回 None。
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return None
    start, end = span or (0, len(ordered))
    window = ordered[start:end]
    if not window:
        return None
    previous = ordered[start - 1] if start > 0 else None
    filename = RECORD_CAMERA_FILES[camera]
    output = output or os.path.join(package_dir, f"{camera}.mp4")
    tmp = output + ".tmp.mp4"
    stderr_path = tmp + ".stderr"
    for stale in (tmp, stderr_path):
        try:
            os.remove(stale)
        except OSError:
            pass

    def frame_bytes(sample):
        return _jpeg_bytes(os.path.join(package_dir, sample["path"], filename))

    last = frame_bytes(previous) if previous is not None else None
    first = None
    for first_index, sample in enumerate(window, start):
        first = frame_bytes(sample)
        if first is not None:
            break
    if first is None:
        return None
    width = height = 0
    try:
        import cv2
        import numpy as _np
        probe = cv2.imdecode(_np.frombuffer(first, dtype=_np.uint8),
                             cv2.IMREAD_COLOR)
        if probe is not None:
            height, width = probe.shape[:2]
    except Exception:  # noqa: BLE001 - 探尺寸失败就回落 cv2 路径
        return None
    if not width or not height:
        return None

    source_frames = {}
    placeholders = 0
    written = 0
    returncode = None
    try:
        with open(stderr_path, "wb") as stderr_file:
            # stderr 落文件而不是 PIPE：编码器话多时 PIPE 写满会和我们写 stdin
            # 互相死等（厂商 repack 同款教训）。
            threads = str(_FINALIZE_THREADS_BUSY)
            command = [ffmpeg, "-y", "-loglevel", "error", "-filter_threads", threads]
            device = _vaapi_device()
            if device:
                # 与 mediacenter 同路：VAAPI 硬编优先。实测 2.4× CPU 收益。
                command += ["-vaapi_device", device]
            command += ["-f", "image2pipe", "-framerate", str(fps),
                        "-c:v", "mjpeg", "-threads", threads, "-i", "-", "-an",
                        "-threads", threads]
            if device:
                command += [
                    "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi",
                    "-qp", str(os.environ.get("CEREBELLUM_RECORD_VAAPI_QP", "26")),
                    "-g", "30", "-movflags", "+faststart", tmp]
            else:
                command += [
                    "-c:v", "libx264",
                    # GOP=30（1s@30fps）：回看页按秒 seek；体积代价约 +27%。
                    "-g", "30", "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart", tmp]
            proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=stderr_file)
            try:
                for frame_index, sample in enumerate(window, start):
                    if frame_index < first_index:
                        data = None
                    elif frame_index == first_index:
                        data = first
                    else:
                        data = frame_bytes(sample)
                    if data is None:
                        placeholders += 1
                        data = last if last is not None else first
                    else:
                        _index_source_frame(source_frames, package_dir, sample,
                                            camera, frame_index, frame_stamps)
                        last = data
                    proc.stdin.write(data)
                    written += 1
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    if proc.stdin is not None and not proc.stdin.closed:
                        proc.stdin.close()
                except OSError:
                    pass
            returncode = proc.wait()
    except Exception:  # noqa: BLE001
        returncode = None
    if returncode != 0 or not written or not os.path.exists(tmp):
        for stale in (tmp, stderr_path):
            try:
                os.remove(stale)
            except OSError:
                pass
        return None
    try:
        os.replace(tmp, output)
    except OSError:
        return None
    try:
        os.remove(stderr_path)
    except OSError:
        pass
    return {
        "url_name": f"{camera}.mp4",
        "frames": int(end),
        "width": int(width),
        "height": int(height),
        "fps": fps,
        "slot_collisions": 0,
        "placeholder_frames": placeholders,
        "placement": "index",
        "source_frames": source_frames,
        "t0_unix_ms": t0_ms,
        **_frame_time_block(ordered, span, t0_ms, fps, frame_stamps),
    }


def _encode_one_camera_video(package_dir, camera, ordered, fps, t0_ms, *,
                             frame_stamps=None, diagnostics=None):
    """单路编码：优先 VFR（按真实帧时刻），失败/关闭时回落 CFR 序号摆位。"""
    native = bool(ordered and ordered[0].get('video_time_axis') == 'simulation')
    if _use_vfr_videos() or native:
        encoded = _encode_camera_video_vfr(
            package_dir, camera, ordered, fps, t0_ms, frame_stamps=frame_stamps,
            diagnostics=diagnostics)
        if encoded:
            return encoded
        if native:
            raise RuntimeError(f'native simulation VFR encoding failed: {diagnostics}')
    encoded = _encode_camera_video(
        package_dir, camera, ordered, fps, t0_ms, frame_stamps=frame_stamps)
    if (encoded and isinstance(diagnostics, dict)
            and diagnostics.get("vfr_requested")
            and not diagnostics.get("vfr_ok")):
        # 回落不是失败：CFR 本身仍可播。但本包不再声称 VFR；把原因随该路
        # 元数据一起落 manifest，验收/排障能区分「按设计关 VFR」与「VFR 坏了」。
        encoded["vfr_fallback"] = {
            "reason": str(diagnostics.get("vfr_error") or "VFR unavailable"),
            "placement": encoded.get("placement"),
        }
    return encoded


def _encode_camera_video(package_dir, camera, ordered, fps, t0_ms, *,
                         span=None, output=None, frame_stamps=None):
    """编一路相机的一个帧段（摆位/占位语义见 _encode_camera_video_cv2 的说明）。

    auto/ffmpeg 均先走 ffmpeg 单遍 mjpeg→H.264：有 VAAPI 用硬编，
    否则用 libx264。ffmpeg 不可用时再回落逐帧 cv2 路径。
    """
    encoder = _record_encoder()
    if encoder in ("auto", "ffmpeg"):
        encoded = _encode_camera_video_ffmpeg(
            package_dir, camera, ordered, fps, t0_ms, span=span, output=output,
            frame_stamps=frame_stamps)
        if encoded is not None:
            return encoded
    return _encode_camera_video_cv2(
        package_dir, camera, ordered, fps, t0_ms, span=span, output=output,
        frame_stamps=frame_stamps)


def _encode_camera_video_cv2(package_dir, camera, ordered, fps, t0_ms, *,
                         span=None, output=None, frame_stamps=None):
    """编一路相机的一个帧段，返回这段的账（编不出来返回 None）。

    摆位（2026-09-12「视频有一段不动」修订）：**帧号 = 样本序号**，不再按
    round((ts − t0) × fps / 1000) 铺槽。槽公式假设相机头戳等距；实测头戳
    带着主机负载引起的相位游走（同一份 49.1s / 1446 样本的 run：局部速率在
    28.8–30.0Hz 之间摆），于是它同时制造两种噪声——两帧抢同一槽（丢帧）与
    空槽重复上一帧（**正是用户看到的「画面停一拍」**），实测 87 帧补位
    （5.7%）。顺序摆位后：帧 i ≡ 样本 i，零丢帧零补位，frames 恒等于样本
    数；帧率仍取 (n−1)/真实时长（_measured_video_fps），所以总时长与真实
    采集时长一致，前端 (at_ms − t0)/1000 × fps 的换算公式照旧成立。

    为什么不走逐帧 VFR：相机头戳那点相位游走（±0.37s/49s）是真源，但它本身
    还随主机负载变化（旧实现同口径实测到 1.22s）——按它摆帧等于把系统抖动
    编码进时间轴；而 CFR 的误差有界（等于局部相位偏差）且不随时间累积。回看
    要的是「每一帧都看得见、总时长对得上」。真实时刻留在 state.json / tar /
    bag 里，那才是训练数据的面；mp4 是给人看的连续面。

    样本 JPEG 解不开时不再让时间轴塌掉：那一帧照写，内容用上一帧（视频/段
    开头用黑帧）——frames 因此恒等于样本数，分段 concat 的帧数对账恒成立
    （旧实现里末尾几帧解不开就直接消失）。

    从 _make_recording_videos 抽出来只为并行；span=None 即整段。span=(start,
    end) 时是分段编码的一段：
    - 帧号是**全局序号**（段首帧号 = start），所以段之间天然对齐、末段 frames
      即总帧数；
    - 段首重解一次上一帧当占位内容（_encode_cameras_parallel 会 concat）；
    - 黑帧占位只属于「还没有任何像素」的开头（视频头或段首上一帧也解不开）。
    """
    import cv2

    start, end = span or (0, len(ordered))
    previous = ordered[start - 1] if start > 0 else None
    window = ordered[start:end]
    filename = RECORD_CAMERA_FILES[camera]
    output = output or os.path.join(package_dir, f"{camera}.mp4")
    # 流式边解码边写帧：全量攒在内存里，长 run（上千帧 1280×720 BGR ≈
    # 2.7MB/帧）会把容器挤到 OOM 被 SIGKILL（实测定额内存下 3 路之一被
    # 截断）。writer 延迟到第一帧到手再开（宽高取自它）；只额外保留
    # 「上一帧」用于解不开的帧占位。
    writer = None
    width = height = 0
    last_image = None
    if previous is not None:
        last_image = cv2.imread(
            os.path.join(package_dir, previous["path"], filename))
    source_frames = {}
    pending = 0        # 已归位、但还没有像素的帧（解不开/段首黑帧）
    placeholders = 0   # 其中写了占位内容的帧数（对账：健康 run 恒 0）
    for frame_index, sample in enumerate(window, start):
        image = cv2.imread(
            os.path.join(package_dir, sample["path"], filename))
        if image is None:
            # 解不开的样本：帧位照占（序号摆位下丢一帧就是全段错位），
            # 像素由后面补——见下面 pending 的冲刷。
            pending += 1
            continue
        if writer is None:
            height, width = image.shape[:2]
            # 回看页由浏览器 <video> 解码，因此只接受 H.264/avc1。
            # mp4v（MPEG-4 Part 2）虽然 OpenCV 能读，Chromium 系不能播放；
            # 若 avc1 不可用就返回失败并保留 JPEG，由回放页逐帧降级。
            for fourcc in ("avc1",):
                candidate = cv2.VideoWriter(
                    output, cv2.VideoWriter_fourcc(*fourcc),
                    fps, (width, height),
                )
                if candidate.isOpened():
                    writer = candidate
                    break
                candidate.release()
            if writer is None:
                break
            if pending:
                # 开头这几帧连像素都没有（形状此刻才知道）：黑帧占位，
                # 帧号不塌——该路视频不会整体前移。
                black = image.copy()
                black[:] = 0
                for _ in range(pending):
                    writer.write(black)
                last_image = black
                placeholders += pending
                pending = 0
        if image.shape[1] != width or image.shape[0] != height:
            image = cv2.resize(image, (width, height))
        if pending:
            # 中间的破帧：用上一帧顶位（last_image 在 writer 打开后必不为
            # None——开头那批已在上面用黑帧冲刷）。
            for _ in range(pending):
                writer.write(last_image)
            placeholders += pending
            pending = 0
        _index_source_frame(source_frames, package_dir, sample, camera, frame_index,
                            frame_stamps)
        writer.write(image)
        last_image = image
    if writer is None:
        return None
    if pending and last_image is not None:
        # 末尾破帧同样占位（旧实现里它们直接消失，段帧数与样本数对不上）。
        for _ in range(pending):
            writer.write(last_image)
        placeholders += pending
    writer.release()
    if last_image is None:
        return None
    return {
        "url_name": f"{camera}.mp4",
        # 序号摆位：帧数恒 = 本段样本数，末段即全局总帧数。
        "frames": int(end),
        "width": width,
        "height": height,
        "fps": fps,
        # 旧摆位（槽公式）的可见性指标，序号摆位下恒 0；重复/黑帧改记
        # placeholder_frames（正常健康 run 恒 0 → 视频里没有一帧是补的）。
        "slot_collisions": 0,
        "placeholder_frames": placeholders,
        # 摆位模式：index = 帧号 ≡ 样本序号（2026-09-12 起）；缺键的老包 =
        # time（帧号 ≡ round((ts−t0)×fps/1000)，空槽补位）。时间轴侧据此选
        # 精确取号方式（replay_timeline._bind_video_frame）。
        "placement": "index",
        "source_frames": source_frames,
        # 构造性锚点：帧 i 的样本时刻 ≡ t0_ms + round(i × 1000 / fps)。
        "t0_unix_ms": t0_ms,
        **_frame_time_block(ordered, span, t0_ms, fps, frame_stamps),
    }


def _encode_camera_video_vfr_pyav(package_dir, camera, ordered, fps, t0_ms, *,
                                  span=None, output=None, frame_stamps=None,
                                  diagnostics=None):
    """按**真实帧时刻**封装 VFR mp4（PyAV 逐帧 pts，90000 时基）——主路径。

    为什么不用 ffmpeg concat（2026-10-26 现场事故）：concat demuxer 的图片流跑
    25fps 时基，`duration 0.033` 被量化成 40ms、同 tick 多帧被丢弃（实测 30fps
    源丢 16%），内容相对播放轴还会漂到 ~1s，回放里就是"画面机械臂在动、波形
    没动"。PyAV 直接给每帧打真实 pts：第 i 帧呈现时刻 = (sample_ms_i − t0)/1000，
    不丢帧、不量化，与动作/波形共用同一批绝对墙钟。

    相机晚开（开头若干样本没这路像素，WHEP 建连抖动时会这样）用**首个可用帧
    回填**到前面的真实时刻——否则该路 mp4 从 0s 起播的就是「0.7s 之后」的画面，
    整段内容前移，看起来就像视频比数据早。中段解不开的帧用上一帧顶位（记账
    placeholder_frames）。

    失败时把**具体原因**写进 ``diagnostics``（可选，落 manifest 供排查），并
    以 warning 记录完整异常栈——绝不静默吞掉后只留下 placement=index。
    """
    if diagnostics is None:
        diagnostics = {}
    diagnostics.update({"vfr_requested": True, "vfr_ok": False,
                        "vfr_error": ""})

    def fail(reason, *, exc_info=False):
        diagnostics["vfr_error"] = str(reason)
        logger.warning("VFR encode failed for %s: %s", camera, reason,
                       exc_info=exc_info)
        return None

    start, end = span or (0, len(ordered))
    window = ordered[start:end]
    native = bool(window and window[0].get('video_time_axis') == 'simulation')
    if len(window) < (1 if native else 2):
        return fail("fewer than 2 frames in window")
    try:
        import av
        import cv2
        import numpy as np
    except Exception as exc:  # noqa: BLE001 - 回落 concat/CFR
        return fail(f"PyAV/OpenCV import failed: {type(exc).__name__}: {exc}")
    from fractions import Fraction

    filename = RECORD_CAMERA_FILES[camera]
    output = output or os.path.join(package_dir, f"{camera}.mp4")
    tmp = output + ".tmp.mp4"
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
    except OSError:
        pass

    def decode(offset):
        """窗口内第 offset 帧的像素（BGR ndarray）或 None。"""
        sample = window[offset]
        raw = _jpeg_bytes(os.path.join(package_dir, sample["path"], filename))
        if raw is None:
            return None
        try:
            array = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        except Exception:  # noqa: BLE001 - 单帧坏图按缺帧处理
            return None
        return array if getattr(array, "size", 0) else None

    # 先找到第一个有像素的样本：它的分辨率决定编码器尺寸（PyAV 不显式给
    # width/height 时会把所有帧缩到 640x480 默认值——现场前视 1280x720 被压成
    # 640x480 就是这个坑），同时它就是"相机晚开"时回填开头的素材。
    first_offset = None
    first_array = None
    for offset in range(len(window)):
        array = decode(offset)
        if array is not None:
            first_offset = offset
            first_array = array
            break
    if first_offset is None:
        return fail("no decodable frame in window")
    frame_height, frame_width = first_array.shape[:2]

    time_base = Fraction(1, 90000)
    container = None
    written = 0
    placeholders = 0
    pts_adjusted = 0
    max_pts_shift_ms = 0.0
    last_pts = None
    try:
        rate = max(1, int(round(float(fps or 30.0))))
        container = av.open(tmp, mode="w", format="mp4")
        stream = container.add_stream("libx264", rate=rate,
                                      width=int(frame_width), height=int(frame_height))
        stream.codec_context.pix_fmt = "yuv420p"
        stream.codec_context.thread_count = _FINALIZE_THREADS_BUSY
        # VFR 的关键：容器/编码器时基固定 90kHz，每帧 pts 由样本绝对时刻决定。
        stream.time_base = time_base
        try:
            stream.codec_context.time_base = time_base
        except Exception:  # noqa: BLE001 - 老版本 av 只认 stream.time_base
            pass
        stream.codec_context.options = {"g": "30", "preset": "veryfast"}
        if native:
            stream.codec_context.options['bf'] = '0'

        def pts_of(index):
            # 毫秒 → 1/90000：ms × 90
            return round(float(ordered[index].get("video_pts_ms", ordered[index]["timestamp_unix_ms"] - t0_ms)) * 90)

        intervals = {pts_of(start+i): (pts_of(start+i+1) if i+1<len(window)
                     else round(window[0].get('video_end_ms', 0)*90))
                     for i in range(len(window))} if native else {}

        def mux(packet):
            if native:
                packet.duration = max(1, intervals[packet.pts]-packet.pts)
            container.mux(packet)

        def emit(frame_array, pts):
            nonlocal written, last_pts, pts_adjusted, max_pts_shift_ms
            # 源样本时间戳是毫秒量化：同一毫秒里的两张真帧会得到相同 PTS。
            # libx264/mux 拒绝非严格递增的 PTS（av.error.ArgumentError EINVAL），
            # 旧实现因此整路人 VFR 静默失败并回落 CFR。这里只把重复/回退的
            # 呈现时刻顺延 1 个 90kHz tick（≈0.011ms），源时间戳与 frame_sample_ms
            # 原样保留；1847 帧量级的累积误差远小于 1ms。
            raw_pts = int(pts)
            if last_pts is not None and raw_pts <= last_pts:
                pts = last_pts + 1
                pts_adjusted += 1
                max_pts_shift_ms = max(
                    max_pts_shift_ms, (pts - raw_pts) / 90.0)
            last_pts = int(pts)
            frame = av.VideoFrame.from_ndarray(frame_array, format="bgr24")
            frame.pts = int(pts)
            frame.time_base = time_base
            for packet in stream.encode(frame):
                mux(packet)
            written += 1

        source_frames = {}
        last_array = first_array
        # 相机晚开：开头缺像素的样本用首个可用帧按时回填（内容不前移）。
        for offset in range(first_offset):
            if native:
                raise RuntimeError('native synchronized recording cannot fill missing camera exposures')
            emit(first_array, pts_of(start + offset))
            placeholders += 1
        for offset in range(first_offset, len(window)):
            pts = pts_of(start + offset)
            array = first_array if offset == first_offset else decode(offset)
            if array is None:
                if native:
                    raise RuntimeError('native synchronized recording has a missing camera exposure')
                placeholders += 1
                array = last_array
            else:
                _index_source_frame(source_frames, package_dir,
                                    window[offset], camera, offset, frame_stamps,
                                    sample_index=start + offset)
            last_array = array
            emit(array, pts)
        if written < (1 if native else 2):
            raise RuntimeError("no decodable frame in window")
        for packet in stream.encode():
            mux(packet)
        container.close()
        container = None
        os.replace(tmp, output)
        # 自检：容器里实际能读出的帧数必须等于我们写进去的帧数（VFR 时最容易
        # 出现"元数据说 N 帧、文件里只剩 M 帧"的静默事故——曾让画面比数据早 1s）。
        written_frames = int(written)
        try:
            probe = cv2.VideoCapture(output)
            try:
                actual_frames = int(probe.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            finally:
                probe.release()
            if actual_frames and abs(actual_frames - written_frames) > 1:
                raise RuntimeError(
                    f"vfr frame count mismatch: wrote {written_frames}, "
                    f"container has {actual_frames}")
        except RuntimeError:
            raise
        except Exception:  # noqa: BLE001 - 探测失败不当编码失败
            pass
    except Exception as exc:  # noqa: BLE001 - 任何失败都回退 concat/CFR
        if container is not None:
            try:
                container.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            os.remove(tmp)
        except OSError:
            pass
        reason = f"{type(exc).__name__}: {exc}"
        return fail(reason, exc_info=True)

    meta = {
        "url_name": f"{camera}.mp4",
        # 帧数 = 实写帧数（含回填/顶位帧），与 frame_sample_ms 逐位对齐。
        "frames": int(written),
        "fps": fps,
        "placement": "vfr",
        "time_axis": "compressed" if any("video_pts_ms" in s for s in ordered) else "wall",
        "slot_collisions": 0,
        "placeholder_frames": placeholders,
        # 源时间戳重复时只顺延呈现 PTS（不改 frame_sample_ms）。这两个字段
        # 让「为什么 PTS 与源毫秒不完全逐字相等」在包内可对账，而不是神秘偏差。
        "pts_adjusted_frames": int(pts_adjusted),
        "pts_adjust_max_ms": round(float(max_pts_shift_ms), 6),
        "source_frames": source_frames,
        "t0_unix_ms": t0_ms,
        **_frame_time_block(ordered, span, t0_ms, fps, frame_stamps),
        **native_simulation_video.video_metadata(window),
    }
    diagnostics.update({"vfr_ok": True, "vfr_error": "",
                        "pts_adjusted_frames": int(pts_adjusted),
                        "pts_adjust_max_ms": round(float(max_pts_shift_ms), 6)})
    width = height = 0
    try:
        probe = cv2_read_size(output)
        if probe:
            width, height = probe
    except Exception:  # noqa: BLE001 - 尺寸只是元数据
        pass
    if width and height:
        meta["width"], meta["height"] = width, height
    return meta


def _encode_camera_video_vfr(package_dir, camera, ordered, fps, t0_ms, *,
                             span=None, output=None, frame_stamps=None,
                             diagnostics=None):
    """VFR 编码入口：PyAV 精确 pts 优先，失败回落 ffmpeg concat，再失败回落 CFR。

    2026-10-26 现场事故（视频比数据早 ~1s）后 PyAV 升级为主路径：旧 concat 实现
    （_encode_camera_video_vfr_concat）会丢 16% 帧且内容漂移，已改为显式开关
    （CEREBELLUM_VIDEO_VFR_CONCAT=1）才启用；默认失败即退回 CFR 序号摆位
    （placement=index 元数据诚实，不再谎报 vfr）。

    ``diagnostics`` 会记录 PyAV 失败的具体原因（异常类型/消息、PTS 顺延帧数），
    由调用方写进 manifest 的 ``vfr_fallback``，避免「静默 index」。
    """
    encoded = _encode_camera_video_vfr_pyav(
        package_dir, camera, ordered, fps, t0_ms,
        span=span, output=output, frame_stamps=frame_stamps,
        diagnostics=diagnostics)
    if encoded:
        return encoded
    if ordered and ordered[0].get('video_time_axis') == 'simulation':
        return None  # Native time cannot silently fall back to a wall/CFR encoder.
    # concat 兜底默认关闭：它会静默丢帧+漂移（25fps 时基量化），产出"元数据
    # 说 vfr、实际轴已错"的包——这比退回 CFR（placement=index，元数据诚实）
    # 更糟。没装 PyAV 的部署请装 av，或显式 CEREBELLUM_VIDEO_VFR_CONCAT=1。
    if os.environ.get("CEREBELLUM_VIDEO_VFR_CONCAT", "").strip().lower() in (
            "1", "true", "yes", "on"):
        return _encode_camera_video_vfr_concat(
            package_dir, camera, ordered, fps, t0_ms,
            span=span, output=output, frame_stamps=frame_stamps)
    if isinstance(diagnostics, dict) and not diagnostics.get("vfr_error"):
        diagnostics["vfr_error"] = "PyAV VFR unavailable"
    return None


def _encode_camera_video_vfr_concat(package_dir, camera, ordered, fps, t0_ms, *,
                                    span=None, output=None, frame_stamps=None):
    """按**真实帧时刻**编码的 VFR mp4——ffmpeg concat 兜底实现（有缺陷）。

    2026-10-26 现场事故后降为兜底：concat demuxer 的时间轴是 image 流的
    25fps 时基，`duration 0.033` 会被量化成 40ms，同一 tick 的多帧被丢
    （实测 30fps 源丢 16% 帧），内容相对播放轴还能漂 ~1s——用户看到
    「画面机械臂在动、波形没动」就是它。真 VFR 见 _encode_camera_video_vfr_pyav。

    为什么需要它（2026-10-26 现场审计）：CFR 摆位（帧 i 播放于 t0 + i/fps）
    默认样本节拍均匀，而实测采样间隔在 34–130ms 之间摆（跨机 RAP 状态读取、
    采样线程轮转），17.9s 的 run 里帧时间轴最多比真实事件早 **1.0s**——
    回放时间轴上「cycle 块 vs 画面」就对不上，且误差随 run 变长累积。

    VFR 后：第 i 帧的呈现时刻 = (frame_sample_ms[i] − t0)/1000，与动作/波形
    用的是同一批绝对墙钟，**零累积误差**；浏览器 <video> 原生支持 VFR mp4，
    前端按 (at_ms − video_t0)/1000 直接 seek 即落在正确画面（见
    replay_timeline.video_anchors 的 placement=vfr 分支）。

    实现：逐帧写 concat 清单（file '...' / duration <帧间秒数>），ffmpeg
    用 `-f concat -safe 0` + `-vsync vfr` 编码；帧号仍 ≡ 样本序号（内容顺序
    不变），只是不再等距播放。JPEG 解不开的帧用上一帧顶位（记账同 CFR）。
    ffmpeg 缺失/失败返回 None，调用方回落 CFR 路径。
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return None
    start, end = span or (0, len(ordered))
    window = ordered[start:end]
    if len(window) < 2:
        return None
    filename = RECORD_CAMERA_FILES[camera]
    output = output or os.path.join(package_dir, f"{camera}.mp4")
    tmp = output + ".tmp.mp4"
    list_path = os.path.join(package_dir, f".{camera}.vfr.txt")
    stderr_path = tmp + ".stderr"
    work_dir = os.path.join(package_dir, f".{camera}.vfr.frames")
    for stale in (tmp, list_path, stderr_path):
        try:
            os.remove(stale)
        except OSError:
            pass
    shutil.rmtree(work_dir, ignore_errors=True)
    os.makedirs(work_dir, exist_ok=True)
    placeholders = 0
    last_bytes = None
    previous = ordered[start - 1] if start > 0 else None
    if previous is not None:
        last_bytes = _jpeg_bytes(os.path.join(package_dir, previous["path"], filename))
    lines = []
    written = 0
    try:
        for offset, sample in enumerate(window):
            raw = _jpeg_bytes(os.path.join(package_dir, sample["path"], filename))
            if raw is None:
                raw = last_bytes
                placeholders += 1 if raw is not None else 0
            if raw is None:
                # 还没有任何像素：跳过这一帧（时间轴仍按真实时刻连续）。
                continue
            last_bytes = raw
            frame_path = os.path.join(work_dir, f"{offset:06d}.jpg")
            with open(frame_path, "wb") as handle:
                handle.write(raw)
            index = start + offset
            next_index = index + 1
            if next_index < len(ordered):
                gap_s = (int(ordered[next_index].get("video_pts_ms", ordered[next_index]["timestamp_unix_ms"]))
                         - int(ordered[index].get("video_pts_ms", ordered[index]["timestamp_unix_ms"]))) / 1000.0
            else:
                gap_s = (1.0 / fps) if fps else 0.033
            gap_s = max(0.001, min(2.0, gap_s))
            # concat demuxer 的相对条目按**清单文件所在目录**解析；清单放在
            # 包根、帧在 .<cam>.vfr.frames/ 下，所以这里必须带子目录名。
            lines.append(f"file '{os.path.join(os.path.basename(work_dir), os.path.basename(frame_path))}'")
            lines.append(f"duration {gap_s:.6f}")
            written += 1
        if written < 2:
            return None
        # concat demuxer 需要最后一帧再列一次（否则末帧时长不被采纳）。
        lines.append(f"file '{os.path.join(os.path.basename(work_dir), f'{written - 1:06d}.jpg')}'")
        with open(list_path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        threads = str(_FINALIZE_THREADS_BUSY)
        command = [ffmpeg, "-y", "-loglevel", "error", "-filter_threads", threads,
                   "-f", "concat", "-safe", "0", "-threads", threads, "-i", list_path,
                   "-an", "-threads", threads,
                   "-fps_mode", "vfr", "-c:v", "libx264", "-g", "30",
                   "-pix_fmt", "yuv420p", "-movflags", "+faststart", tmp]
        with open(stderr_path, "wb") as stderr_file:
            completed = subprocess.run(command, cwd=package_dir,
                                       stdout=subprocess.DEVNULL,
                                       stderr=stderr_file, timeout=600)
        if completed.returncode != 0 or not os.path.exists(tmp):
            return None
        os.replace(tmp, output)
        meta = {
            "url_name": f"{camera}.mp4",
            "frames": int(end),
            "fps": fps,
            "placement": "vfr",
            "time_axis": "compressed" if any("video_pts_ms" in s for s in ordered) else "wall",
            "slot_collisions": 0,
            "placeholder_frames": placeholders,
            "source_frames": {},
            "t0_unix_ms": t0_ms,
            **_frame_time_block(ordered, span, t0_ms, fps, frame_stamps),
        }
        width = height = 0
        try:
            probe = cv2_read_size(output)
            if probe:
                width, height = probe
        except Exception:  # noqa: BLE001 - 尺寸只是元数据
            pass
        if width and height:
            meta["width"], meta["height"] = width, height
        return meta
    except Exception:  # noqa: BLE001 - 任何失败都回落 CFR
        return None
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        for stale in (list_path, stderr_path):
            try:
                os.remove(stale)
            except OSError:
                pass


def cv2_read_size(path):
    """mp4 → (width, height)；读不到返回 None。"""
    try:
        import cv2
        cap = cv2.VideoCapture(path)
        try:
            if not cap.isOpened():
                return None
            return (int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                    int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        finally:
            cap.release()
    except Exception:  # noqa: BLE001
        return None


def _use_vfr_videos():
    """VFR 编码开关（默认开；现场要退回 CFR 可设 CEREBELLUM_VIDEO_VFR=0）。"""
    return os.environ.get("CEREBELLUM_VIDEO_VFR", "1").strip().lower() not in (
        "0", "false", "off", "no")


def _strip_encoded_camera_jpegs(package_dir, videos):
    """像素单源化（视频去重，不与 mp4 存两份同一批像素）。

    只有 ``videos[camera]["source_frames"]`` 给出**逐样本身份铁证**时才删该
    样本的源 JPEG：sample.json 里 ``images.camera_<cam>.frame_id`` 必须是非空
    字符串，且 ``source_frames["id:" + frame_id]`` 存在、映射帧号是
    ``[0, frames)`` 内的整数。frame_id 是相机侧唯一身份；时间戳不参与删除
    决策——VFR 故障下两帧可共享同一毫秒，timestamp-only 键是旧包/旧消费者
    的近邻索引，绝不能拿来证明像素已编码。

    ``_index_source_frame`` 只在编码侧真正解出并写入该帧像素时记账
    （ffmpeg/cv2 两条路径都一样），所以 ``id:`` 映射就是「原 JPEG 的像素确实
    进了 mp4」的证明。仅凭 frames>0、仅凭旧 timestamp 键、缺 sample.json、
    缺/空/非法 frame_id、身份不在映射里、帧号越界/非法，一律保留 JPEG 兜底；
    绝不回退最近邻时刻，也不把「有视频」当成「全部源图已编码」。元数据
    （sample.json / state.json）一律不动：F6 状态面板与指纹绑定照常可用；
    资产路由不改，老包（仍有 JPEG）不受影响。"""
    if any(v.get('time_axis') == 'simulation' for v in (videos or {}).values() if isinstance(v, dict)):
        return  # Preserve original native pixels and the zero-duration endpoint exposure.
    frames_dir = os.path.join(package_dir, "frames")
    try:
        names = os.listdir(frames_dir)
    except OSError:
        return
    encoded = {}
    for camera, file_name in RECORD_CAMERA_FILES.items():
        video = (videos or {}).get(camera)
        if not isinstance(video, dict):
            continue
        total = _int_or_zero(video.get("frames"))
        source_frames = video.get("source_frames")
        if total <= 0 or not isinstance(source_frames, dict) or not source_frames:
            continue
        encoded[camera] = (file_name, source_frames, total)
    if not encoded:
        return
    for name in names:
        sample = os.path.join(frames_dir, name)
        if not os.path.isdir(sample):
            continue
        metadata = json_store.read_dict(os.path.join(sample, "sample.json")) or {}
        images = metadata.get("images")
        images = images if isinstance(images, dict) else {}
        for camera, (file_name, source_frames, total) in encoded.items():
            image = images.get("camera_" + camera)
            if not isinstance(image, dict):
                continue
            frame_id = image.get("frame_id")
            if not isinstance(frame_id, str) or not frame_id.strip():
                continue
            key = "id:" + frame_id
            if key not in source_frames:
                continue
            frame_index = source_frames[key]
            if (isinstance(frame_index, bool)
                    or not isinstance(frame_index, int)
                    or not 0 <= frame_index < total):
                continue
            try:
                os.remove(os.path.join(sample, file_name))
            except OSError:
                pass


def _archive_task_files(ctx, log_path, watch_log_path, exit_path):
    package_dir = ctx["package_dir"]
    for source, target in (
        (log_path, "vla.log"),
        (watch_log_path, "watcher.log"),
        (_run_file(ctx["task_id"], "watcher-reviews.json"), "watcher-reviews.json"),
        (_run_file(ctx["task_id"], "runtime-events.jsonl"), "runtime-events.jsonl"),
        (_run_file(ctx["task_id"], "plan.json"), "plan.json"),
        # Runtime Plan audit trail (revision/operation/source).  Replay needs it
        # to distinguish a hot edit from a step advance even after run.json was
        # rewritten; package-only machines must retain the same evidence.
        (_run_file(ctx["task_id"], "plan_updates.jsonl"), "plan_updates.jsonl"),
        (exit_path, "vla_exit.json"),
        (_run_file(ctx["task_id"], "takeover.jsonl"), "takeover.jsonl"),
        (_run_file(ctx["task_id"], "takeover_trajectory.jsonl"),
         "takeover_trajectory.jsonl"),
        # F5.3: 语音链路逐 run 台账（录音窗口/识别透传），随包归档。
        (_run_file(ctx["task_id"], "asr_markers.jsonl"), "asr_markers.jsonl"),
        (_run_file(ctx["task_id"], "asr_used.jsonl"), "asr_used.jsonl"),
        # F3.7: robot_rpc 逐事件墙钟日志（VLA 请求/推理/执行），run 目录
        # 采集进包（路径由 _launch_run 注入 CEREBELLUM_MOTION_VLA_LOG_PATH）。
        (_run_file(ctx["task_id"], "robot_rpc.jsonl"), "robot_rpc.jsonl"),
        # F12: run 自留信箱（Monitor 抄送自己的落件）随包归档——回放 Mails
        # 轨道在脱离 run 目录的机器上仍可读。
        (_run_file(ctx["task_id"], "monitor_inbox.jsonl"), "monitor_inbox.jsonl"),
    ):
        if not source:
            continue
        try:
            shutil.copy2(source, os.path.join(package_dir, target))
        except OSError:
            pass
    # 统一系统事件流：把一次 run 内各子系统（人工输入 / 运行时 / 接管 / 计划 /
    # 运动 / 判定 / 监视 / 邮件）的落盘事件按统一时钟归并，落一份进包
    # （system-events.jsonl）。回放的「系统事件」轨在脱离 run 目录的机器上也能
    # 复盘；包内这份是收尾时的快照，读时归并逻辑仍以 run_events 为准。
    try:
        import run_events as _run_events

        payload = _run_events.collect_events(ctx["task_id"], limit=4000)
        events = payload.get("events") if isinstance(payload, dict) else None
        if events:
            with open(os.path.join(package_dir, "system-events.jsonl"), "w",
                      encoding="utf-8") as handle:
                for event in events:
                    handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception as exc:  # 审计面 best-effort：归档失败不阻断收尾
        print(f"system events archive incomplete: {type(exc).__name__}", flush=True)
    input_dir = os.path.join(_run_dir(ctx["task_id"]), "watcher_inputs")
    if ctx.get("recording_mode") != "log" and os.path.isdir(input_dir):
        try:
            shutil.copytree(input_dir, os.path.join(package_dir, "watcher_inputs"), dirs_exist_ok=True)
        except OSError as exc:
            print(f"watcher input archive incomplete: {type(exc).__name__}", flush=True)
    # 留存语音随包归档（ASR 录音 <run>/audio/* + 接管理由录音根平放量 *）：
    # 回放时间线语音轨的 audio_file 均相对包内 audio/ 解析；zip 走整目录
    # walk，拷进来即进下载包。
    try:
        run_dir = _run_dir(ctx["task_id"])
        audio_names = []
        try:
            audio_names.extend(os.listdir(os.path.join(run_dir, "audio")))
        except OSError:
            pass
        try:
            audio_names.extend(
                name for name in os.listdir(run_dir)
                if name.startswith("takeover_reason_"))
        except OSError:
            pass
        audio_names = [name for name in audio_names
                       if _AUDIO_FILE_RE.fullmatch(name)]
        if audio_names:
            pkg_audio = os.path.join(package_dir, "audio")
            os.makedirs(pkg_audio, exist_ok=True)
            for name in audio_names:
                for source_dir in (os.path.join(run_dir, "audio"), run_dir):
                    source = os.path.join(source_dir, name)
                    if os.path.isfile(source):
                        try:
                            shutil.copy2(source, os.path.join(pkg_audio, name))
                        except OSError:
                            pass
                        break
    except ValueError:
        pass
    # Measured trajectories are written directly into this task's package by
    # trajectory_replay. No robot paths or shared volume are involved.


def _check_vendor_bag(ctx):
    """Best-effort vendor bag integrity check right after StopRecord.

    Returns a manifest-ready dict; every failure path degrades to a recorded
    check_error instead of raising so a recorder hiccup never sinks the
    replay package."""
    bag_name = (ctx.get("vendor_stop") or {}).get("bag_name") or \
        (ctx.get("vendor_record") or {}).get("bag_name") or ""
    result = {
        "bag_name": bag_name,
        "checked": False,
        "in_queue": False,
        "complete": None,
        "missing_topics": [],
        "check_error": "",
    }
    if not bag_name:
        result["check_error"] = "no vendor bag recorded"
        return result
    try:
        stub, timeout = _context_stub(ctx, 20.0)
        check = stub.CheckRecordBag(
            CheckRecordBagRequest(bag_name=bag_name), timeout=timeout
        )
        # 厂商 quirk（真机实测）：res=True 只是「调用完成」而非「包在」——已删
        # 的包也 res=True 且 error="tar file not found"；其库存列表删除后仍留
        # 陈旧名字。包在不在队列，只能认「res 且无 error」。
        result.update({
            "checked": True,
            "in_queue": bool(check.ok) and not check.error,
            "complete": bool(check.complete),
            "missing_topics": list(check.missing_topics),
            "check_error": check.error or "",
        })
    except Exception as exc:  # noqa: BLE001 - 尽力校验，任何异常落档即返
        result["check_error"] = f"{type(exc).__name__}: {exc}"
    return result



_FINALIZE_TIMEOUT_S = float(os.environ.get(
    "CEREBELLUM_FINALIZE_TIMEOUT_S", str(1800 / standard_bag.archive_duty_cycle())))

# ── 收尾让路（2026-09-11「连续快起快停第二轮开始卡」根因修复）──────────────
# 现场实测（17:42 那一批，5 轮 1s 跑/1s 停）：收尾子进程 1.4-2.8 核、8-13 s，
# 操作员的手速让下一轮 run 恰好压在它上面。以「上一包 manifest 落盘」为界算
# gap：gap<0（下一轮早于上一包收尾）的 8 次运行 100% 退化（首 cycle
# superseded 76-118、capture_ms 54-280ms）；gap≥300s 的 13 次干净（1-17、
# 23-40ms）。flock 串行闸只保证「不并排编码」，挡不住「编码与活动 run 重叠」，
# 所以补一道时间维度的门：平台空闲满 _FINALIZE_IDLE_GATE_S 秒才开编码。
# 硬约束：收尾绝不许丢——等满 _FINALIZE_IDLE_WAIT_MAX_S 或排队超过
# _FINALIZE_BACKLOG_MAX 个就照跑（宁可有噪声，不可无视频）。
# 空闲窗阈值 12 → 25 s（2026-09-11 三测）：操作员的连跑节奏是 8–30 s 一轮，
# 12 s 的门恰好落在两轮之间——现场看到「收尾 207% 在跑、下一轮 run 已经开始」，
# 等于又把编码叠回活动 run 上。25 s ≈「操作员确实停手了」；连跑期间门根本不
# 开，所有包排队，等停手后按空闲档排空（阀门 12 / 最多等 120 s 兜底不丢）。
# 25 → 12 s（2026-09-12）：门是为了「别让编码压在新 run 上」，而编码已经快 5 倍
# （且还要再切段），真来 run 又有 _FinalizeYielder 的整进程 SIGSTOP 兜底——继续
# 按连跑节奏（8-30s/轮）等满 25 s 只是白等。实测那条 72s 任务的 waited_s=20.26
# 全花在等阈值上，这一项就占掉回看等待的 1/4。
_FINALIZE_IDLE_GATE_S = max(
    0.0, float(os.environ.get("CEREBELLUM_FINALIZE_IDLE_GATE_S", "12")))
_FINALIZE_IDLE_WAIT_MAX_S = max(
    0.0, float(os.environ.get("CEREBELLUM_FINALIZE_IDLE_WAIT_MAX_S", "120")))
# 2026-09-11 二测（用户又跑了 6 轮）：阀门 3 太浅——现场 manifest 里连出
# backlog=5/6/7，等于门直接失效、编码照样压在活动 run 上（那几轮首 cycle
# superseded 又回到 48-68）。阀门抬到 12：宁可让包排队等空闲窗（回看页照旧
# 显示「编码中」，收尾一个不丢），也不在机械臂动的时候抢核。
_FINALIZE_BACKLOG_MAX = max(
    1, int(os.environ.get("CEREBELLUM_FINALIZE_BACKLOG_MAX", "12")))
# 空闲只表示没有活动任务。页面、实时媒体和桌面应用仍然需要资源。
_FINALIZE_THREADS_IDLE = max(
    1, int(os.environ.get("CEREBELLUM_FINALIZE_THREADS_IDLE", "1")))
_FINALIZE_THREADS_BUSY = max(
    1, int(os.environ.get("CEREBELLUM_FINALIZE_THREADS", "1")))
def _env_flag(name: str, *, default: bool = False) -> bool:
    """env 布尔开关：未设置或空取 default，"0/false/no/off" 为关，其余为开。

    写成函数是因为现场踩过坑：常数当初写成 str(env).lower() not in (...)，续行反
    斜杠一丢就变成 str(bool) —— 恒为真、env 完全失效且没有任何报错。"""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


_FINALIZE_CPUSET = os.environ.get("CEREBELLUM_FINALIZE_CPUSET", "").strip()
# 空闲窗档的绑核（2026-09-12「把多核发挥出来」）：空 = 不钉，子进程吃容器整张
# mask。why：让路门已经保证开始编码时平台静默 ≥25s，而编码期间真来了 run 有
# _FinalizeYielder 整进程 SIGSTOP 兜底——空闲窗里再把自己钉死在一颗核上，只是让
# 旁边 10 颗核空转（实测 2020 样本 ×3 路 = 285s）。忙档仍钉单核（门外无保护）。
# 支持 "10" / "2-9" / "0,2-11" 三种写法。
_FINALIZE_CPUSET_IDLE = os.environ.get(
    "CEREBELLUM_FINALIZE_CPUSET_IDLE", "").strip()
# 显式开启后才在空闲窗内并行。
_FINALIZE_PARALLEL_CAMERAS = _env_flag(
    "CEREBELLUM_FINALIZE_PARALLEL_CAMERAS", default=False)
# 编码期间让路（2026-09-11 四测，真根因）：门只决定「什么时候开始编码」，
# 决定不了「编码期间又来 run」。实测单次收尾 96–298 s（flock 排队 + 编码），
# 操作员 30–60 s 一轮 → 编码在整个连跑期 100% 在跑，那几轮台账：发布 p95
# 0.7→7.5 ms、superseded 2%→27%、发布线程 runqueue 等待 75→1065 ms/2 s
# （≈半个 chunk 没拿到 CPU），机械臂即「高频率走停走停、像掉帧」。
# 对策：活动 run 期间给子进程 SIGSTOP，空闲 ≥ RESUME_S 再 SIGCONT——编码
# 从「与 run 抢 CPU」变成「只在空档推进」。收尾只被推迟、永不丢（超时按
# 未挂起时长计，排队阀门 12 兜底）。
_FINALIZE_YIELD_ENABLED = str(
    os.environ.get("CEREBELLUM_FINALIZE_YIELD", "1")).strip().lower() not in (
        "0", "false", "no", "off")
_FINALIZE_YIELD_RESUME_S = max(
    0.0, float(os.environ.get("CEREBELLUM_FINALIZE_YIELD_RESUME_S", "6")))
# 50 ms（构造函数本身已把下限钉在 0.05）：默认 0.5 s 时，新 run 已经起跑、
# 编码子进程最多还会再抢 500 ms CPU。直接用下限，且首拍立即判（见 _run）。
_FINALIZE_YIELD_POLL_S = 0.05
_FINALIZE_IDLE_POLL_S = 0.25
_finalize_inflight = 0
_finalize_inflight_lock = threading.Lock()

# ── 收尾并发硬闸（2026-09-15 现场事故修复）──────────────────────────────────
# 现场：让路门 + flock 只保证「不同时
# 开始」，挡不住风暴。11:00 起 backlog 跳门（>12 就不等）+ flock 等 900s 超时
# 照跑，叠到 19 个 record_finalize 子进程；单进程 RSS 1.4GB、宿主 15GB 内存
# 只剩 218MB、swap 100%、kbcommit 273%、%idle 2.87%，Chrome 主进程 SIGTRAP
# 整页退出、整机假死只能硬重启。这里给「平台进程同时存在的收尾子进程数」钉
# 一个不可绕过的上限（与门/backlog/锁彼此独立），并把 flock 超时从「照跑」
# 改成「退出码 3 = 延后」，父进程排队重试——收尾不丢靠队列，不靠并排开编。
_FINALIZE_MAX_WORKERS = max(
    1, int(os.environ.get("CEREBELLUM_FINALIZE_MAX_WORKERS", "1")))
# 父进程等待一个空闲 worker 槽位的最长时间（秒）；到点不 spawn，本次直接返回
# 延后错误交上层重试。默认 1h：够长到不会误伤，又不会把 run 线程永久挂住。
_FINALIZE_WORKER_WAIT_S = max(
    1.0, float(os.environ.get("CEREBELLUM_FINALIZE_WORKER_WAIT_S", "3600")))
# 子进程回报「延后」后的重试次数与间隔（父进程持有 worker 槽位重试）。
_FINALIZE_DEFER_RETRIES = max(
    0, int(os.environ.get("CEREBELLUM_FINALIZE_DEFER_RETRIES", "20")))
_FINALIZE_DEFER_SLEEP_S = max(
    0.0, float(os.environ.get("CEREBELLUM_FINALIZE_DEFER_SLEEP_S", "30")))
_finalize_workers_sem = threading.BoundedSemaphore(_FINALIZE_MAX_WORKERS)


def _wait_for_finalize_window(idle_probe, *, gate_s=None,
                              wait_max_s=None) -> dict:
    """等平台进入空闲窗再开编码；返回记账 dict（落 manifest）。

    判据由调用方注入（本模块不 import server 内部）：idle_probe() 返回平台已
    空闲秒数，0 = 正忙（run 在跑或刚起），inf = 从来没有 run 过。"""
    gate = _FINALIZE_IDLE_GATE_S if gate_s is None else max(0.0, float(gate_s))
    wait_max = (_FINALIZE_IDLE_WAIT_MAX_S if wait_max_s is None
                else max(0.0, float(wait_max_s)))
    report = {
        "gate_s": round(gate, 3),
        "wait_max_s": round(wait_max, 3),
        "gated": False,
        "waited_s": 0.0,
        "quiet_s": None,
        "reason": "no_probe",
    }
    if idle_probe is None or gate <= 0:
        return report
    started = time.monotonic()
    deadline = started + wait_max
    while True:
        try:
            quiet = float(idle_probe())
        except Exception as exc:  # noqa: BLE001 - 判据坏了就直跑，不拖收尾
            report["reason"] = f"probe failed: {type(exc).__name__}: {exc}"
            report["waited_s"] = round(time.monotonic() - started, 3)
            return report
        report["quiet_s"] = None if quiet == float("inf") else round(quiet, 3)
        if quiet >= gate:
            report["reason"] = "idle_window"
            report["gated"] = True
            break
        if time.monotonic() >= deadline:
            report["reason"] = "wait_timeout"
            break
        time.sleep(_FINALIZE_IDLE_POLL_S)
    report["waited_s"] = round(time.monotonic() - started, 3)
    return report


def _begin_finalize_window(ctx, idle_probe) -> tuple[dict, float]:
    """进门的记账：在飞计数 +1，排队过深就跳过等待（防连续起停饿死收尾）。"""
    global _finalize_inflight
    with _finalize_inflight_lock:
        _finalize_inflight += 1
        backlog = _finalize_inflight
    if backlog > _FINALIZE_BACKLOG_MAX:
        gate = {
            "gate_s": round(_FINALIZE_IDLE_GATE_S, 3),
            "wait_max_s": round(_FINALIZE_IDLE_WAIT_MAX_S, 3),
            "gated": False,
            "waited_s": 0.0,
            "quiet_s": None,
            "reason": f"backlog={backlog}",
        }
    else:
        gate = _wait_for_finalize_window(idle_probe)
    ctx["finalize_gate"] = gate
    return gate, time.monotonic()


def _finish_finalize_window(ctx, started_mono, proc, *, gate=None,
                            threads=None, cpuset=None, cpuset_applied=None,
                            scheduler=None, parallel=None, chunks=None,
                            peak_rss_kb=None, yield_stats=None) -> None:
    """出门的记账：墙钟、返回码与本次资源档落 ctx，并放掉在飞计数。

    异常路径也必须走到——在飞计数漏减一次，后面所有收尾的让路判据都会被永久
    抬高（排队数虚高 → 门失效）。

    cpuset = 本次要求的绑核；cpuset_applied = 子进程回报的实际绑核（子进程没
    权限/核数不够时两者不同——这正是 2026-09-11 现场「要求绑核但 cpuset=null」
    看不出来的坑，两个字段分开记才可对账）。yield_stats 记挂起让路的次数与
    时长（stops=0 说明本次编码期间没有 run 抢过）。"""
    global _finalize_inflight
    try:
        if ctx is not None:
            wall_s = time.monotonic() - started_mono
            paused_s = float((yield_stats or {}).get("paused_s") or 0.0)
            ctx["finalize_timeline"] = {
                "duration_s": round(wall_s, 3),
                "active_s": round(max(0.0, wall_s - paused_s), 3),
                "rc": getattr(proc, "returncode", None),
                "worker": "subprocess",
                "threads": threads,
                "cpuset": cpuset,
                "cpuset_applied": cpuset_applied,
                "scheduler": scheduler,
                # 三路是否并行（2026-09-12 提速档）：与 cpuset 一起构成「本次收尾
                # 拿了多少机器」的完整读数。
                "parallel": None if parallel is None else bool(parallel),
                # 每路切了几段并行（1 = 单链）；与 parallel/cpuset 一起构成
                # 「本次收尾拿了多少机器」的读数。
                "chunks": chunks,
                # worker 峰值常驻内存（VmHWM，2026-09-15 加）：单进程实测
                # 1.4GB，并排 19 个即内存耗尽——manifest 里落一笔，事后能直接
                # 把「这批收尾一共要多少内存」算出来。
                "peak_rss_kb": peak_rss_kb,
                "yield": yield_stats,
            }
    finally:
        with _finalize_inflight_lock:
            _finalize_inflight = max(0, _finalize_inflight - 1)


def _record_video_mode() -> str:
    """视频档位（借鉴厂商 recorder：**从不本地转码**，只落已编码流）。

    * `eager`（默认）：收尾子进程把三路相机 JPEG 软编成 MP4 —— 收尾里最贵的
      一段（实测 JPEG 解码 4.8ms + x264 5.7ms 每帧，单核约 21 fps）。
    * `defer`：**不转码**。源 JPEG 帧、native 索引与云侧标准 bag 照常产出，
      回看页走逐帧面（ReplayView 缺 mp4 时本就回落逐帧）。拿 CPU 换磁盘：
      源 JPEG 不再被 mp4 去重删除，包会比 eager 大约一个「帧体量」。
      数据集面（标准 bag）不受影响 —— 它本来就是那批 JPEG。

    环境变量 `CEREBELLUM_RECORD_VIDEO_MODE`；非法值一律按 eager 处理
    （宁可贵，绝不静默丢视频）。不要视频媒体请走既有 record_video=False。"""
    raw = str(os.environ.get("CEREBELLUM_RECORD_VIDEO_MODE", "eager")
              ).strip().lower()
    return raw if raw in ("eager", "defer") else "eager"


def _record_encoder() -> str:
    """MP4 编码器选择（实测定档，2026-09-15 本机 i5/Intel iGPU 基准）。

    * @@auto@@（默认）：有可用 VAAPI 渲染节点就走 ffmpeg+h264_vaapi —— 与
      mediacenter 同一条路（厂商也是 VAAPI 硬编优先）。实测 1280×720×300 帧：
      libx264 children_cpu 8.65s → h264_vaapi 3.62s（**2.4×**，墙钟 3.25s→2.87s）。
      没有 VAAPI 时使用 libx264，保证产物为浏览器可播放的 H.264。
    * @@ffmpeg@@：强制 ffmpeg（有 VAAPI 用 VAAPI，否则 libx264）。
    * @@cv2@@：强制旧的逐帧 OpenCV 路径（回滚/对照）。

    libx264 对 cv2 没有 CPU 优势，但 cv2 在当前 Desktop 镜像中只能
    产生浏览器不支持的 mp4v，所以可播放性优先于编码成本。

    环境变量 @@CEREBELLUM_RECORD_ENCODER@@。
    """
    raw = str(os.environ.get("CEREBELLUM_RECORD_ENCODER", "auto")
              ).strip().lower()
    return raw if raw in ("auto", "ffmpeg", "cv2") else "auto"


def _vaapi_device():
    """可用的 VAAPI 渲染节点路径（None = 硬编不可用）。

    容器必须把宿主 @@/dev/dri@@ 透进来（compose/provision 已加
    @@--device /dev/dri@@）；没有设备时 ffmpeg 的 h264_vaapi 会直接失败。
    @@CEREBELLUM_RECORD_VAAPI=0@@ 可显式关掉（对照/排障）。
    """
    if str(os.environ.get("CEREBELLUM_RECORD_VAAPI", "1")
           ).strip().lower() in ("0", "false", "no", "off"):
        return None
    for node in ("/dev/dri/renderD128", "/dev/dri/renderD129"):
        if os.path.exists(node):
            return node
    return None


def _native_recording_flag(ctx) -> bool:
    return str((ctx.get("vendor_record") or {}).get("record_backend") or "") == "native"


def _standard_bag_metadata(ctx):
    """/diversity_data 随包的业务标签（空值键不落）：与 manifest 同名同源。"""
    return {
        "task": ctx.get("task"),
        "detail": ctx.get("detail"),
        "run_mode": ctx.get("run_mode"),
        "vla_backend": ctx.get("vla_backend"),
        "card_id": ctx.get("card_id"),
        "operator_id": ctx.get("operator_id"),
        "grounding_id": ctx.get("grounding_id"),
    }


_FINALIZE_STANDARD_BAG_NAME = "_finalize_standard_bag.json"


def _defer_standard_bag():
    return (_env_flag("CEREBELLUM_STANDARD_BAG", default=True)
            and os.environ.get("CEREBELLUM_STANDARD_BAG_MODE", "on_demand") != "eager")


def _build_standard_bag_if_enabled(package_dir, samples, ctx, ended_ms=None):
    """云端 rosbag-parse 标准 bag 导出（infra/rosbag-parse 契约，standard_bag.py）。

    默认开启（CEREBELLUM_STANDARD_BAG=0/false 关闭）；未勾选录制/无帧样本时不
    记账跳过。导出必须在 JPEG 去重删除之前跑（bag 主源就是源 JPEG），因此由
    编码路径在去重前调用。返回值进 manifest.standard_bag；任何失败在
    standard_bag.build_standard_bag 内部已退化为 {"ok": False, "error"}，
    本函数只为记账取回，不再额外兜底。"""
    mode = ctx.get("recording_mode")
    if mode == "log":
        return None
    if mode is None and os.environ.get("CEREBELLUM_STANDARD_BAG", "1") in ("0", "false", "False"):
        return None
    if ctx.get("standard_bag_done") or ctx.get("defer_standard_bag"):
        # 按需补编（defer 档）只补 MP4：标准 bag 在收尾时已经导出过，重导等于把
        # 几百 MB 的 tar 再写一遍。
        return None
    if not ctx.get("record_video") or not samples:
        return None
    with standard_bag.export_slot(package_dir):
        return _build_or_reuse_standard_bag(package_dir, samples, ctx, ended_ms)


def _build_or_reuse_standard_bag(package_dir, samples, ctx, ended_ms):
    from bag_export_queue import deferred, has_duplicate_raw_images

    checkpoint_path = os.path.join(package_dir, _FINALIZE_STANDARD_BAG_NAME)
    manifest = json_store.read_dict(os.path.join(package_dir, "manifest.json")) or {}
    replacing_raw_bag = deferred(manifest) and has_duplicate_raw_images(manifest.get("standard_bag"))
    for previous in (json_store.read_dict(checkpoint_path), manifest.get("standard_bag")):
        if not isinstance(previous, dict) or not previous.get("ok"):
            continue
        if replacing_raw_bag and has_duplicate_raw_images(previous):
            continue
        tar_name = previous.get("file")
        if (not isinstance(tar_name, str) or not tar_name.endswith(".tar")
                or os.path.basename(tar_name) != tar_name):
            continue
        try:
            size = os.path.getsize(os.path.join(package_dir, tar_name))
            if size > 0 and size == previous.get("size_bytes"):
                return previous
        except OSError:
            pass
    result = standard_bag.build_standard_bag(
        package_dir,
        ctx["task_id"],
        ctx.get("instruction", ""),
        ctx.get("started_ms"),
        samples,
        metadata=_standard_bag_metadata(ctx),
        ended_ms=ended_ms,
        replacing_raw_bag=replacing_raw_bag,
        include_source=ctx.get("recording_mode") == "collection",
    )
    if result.get("ok"):
        try:
            json_store.write_json(checkpoint_path, result)
        except OSError:
            pass
    return result


def _encode_videos_inline(package_dir, samples, ctx, ended_ms, note=""):
    """旧的内联编码路径：子进程不可用/失败时的兜底，行为与迁移前逐字一致。

    返回 (videos, native_episode_path, error)；标准 bag 记账经
    ctx["standard_bag"] 传出（子进程路径同款约定）。顺序：编码 → native 索引
    → 标准 bag（JPEG 源帧还在盘上）→ JPEG 去重。"""
    native_recording = _native_recording_flag(ctx)
    from recording_archive import prepare_source_previews
    prepare_source_previews(package_dir, samples)
    # 录制空窗口剪集只作用于视频媒体：native_episode/标准 bag 的数据面照常全录。
    video_samples, video_fps = _apply_video_skip(samples, ctx)
    # defer 档不转码（厂商方法）：源 JPEG 留下当回看逐帧面；下文
    # _strip_encoded_camera_jpegs(package_dir, {}) 对空 videos 自动 no-op。
    videos = ({} if ctx.get("skip_encode")
              else _make_recording_videos(package_dir, video_samples,
                                          fps_override=video_fps))
    native_episode = None
    if native_recording and ctx.get("record_video"):
        native_episode = _write_native_episode(
            package_dir,
            ctx["task_id"],
            ctx.get("instruction", ""),
            ctx["started_ms"],
            ended_ms,
            samples,
            videos if isinstance(videos, dict) else {},
        )
    standard_bag_meta = _build_standard_bag_if_enabled(
        package_dir, samples, ctx, ended_ms)
    if standard_bag_meta:
        ctx["standard_bag"] = standard_bag_meta
    if not ctx.get("recording_mode") and not ctx.get("defer_standard_bag"):
        _strip_encoded_camera_jpegs(package_dir, videos)
    error = ("finalize worker unavailable; inline fallback"
             + (f" ({note})" if note else ""))
    return videos, native_episode, error


class _FinalizeYielder:
    """活动 run 期间挂起收尾编码子进程，空闲后放行（SIGSTOP/SIGCONT）。

    判据由调用方注入：idle_probe() 返回平台已空闲秒数（0 = 正忙，inf = 从没跑
    过 run）。quiet <= 0 挂起；quiet >= resume_s 放行；中间带保持原状（迟滞），
    避免操作员 8–30 s 的连跑节奏把子进程反复停/放。

    SIGSTOP 对进程是原子的：编码线程停在指令边界，写了一半的 MP4/zip 保持打开
    状态，SIGCONT 后从原处继续——不产生半成品，也不需要重做。
    """

    def __init__(self, proc, idle_probe, *, poll_s=_FINALIZE_YIELD_POLL_S,
                 resume_s=_FINALIZE_YIELD_RESUME_S,
                 enabled=_FINALIZE_YIELD_ENABLED, process_group=False) -> None:
        self.proc = proc
        self.idle_probe = idle_probe
        self.poll_s = max(0.05, float(poll_s))
        self.resume_s = max(0.0, float(resume_s))
        self.enabled = bool(enabled) and idle_probe is not None
        self.process_group = process_group
        self.stops = 0
        self.resumes = 0
        self.probe_errors = 0
        self.paused = False
        self._paused_at: float | None = None
        self._paused_total_s = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def attach(self, proc):
        self.proc = proc
        return self

    def start(self):
        if not self.enabled or self.proc is None:
            return self
        self._thread = threading.Thread(
            target=self._run, name="finalize-yield", daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        # 首拍立即判：start() 只起线程，idle_probe 不在 motion 启动线程里同步跑；
        # 监督线程也不先等一个 poll_s，避免新 run 已起跑时编码再白抢半秒 CPU。
        while not self._stop.is_set():
            if self.proc.poll() is not None:
                break
            try:
                quiet = float(self.idle_probe())
            except Exception:  # noqa: BLE001 - 判据坏了就当空闲，绝不卡死收尾
                self.probe_errors += 1
            else:
                if quiet == float("inf"):
                    quiet = 1e9
                if quiet <= 0.0:
                    self._pause()
                elif quiet >= self.resume_s:
                    self._resume()
            if self._stop.wait(self.poll_s):
                break

    def _signal(self, sig) -> bool:
        try:
            if self.process_group:
                os.killpg(self.proc.pid, sig)
            else:
                os.kill(self.proc.pid, sig)
            return True
        except OSError:
            return False

    def _pause(self) -> None:
        with self._lock:
            # stop() may time out joining a blocked idle probe. Its delayed
            # result must never suspend a child after shutdown resumed it.
            if self.paused or self._stop.is_set():
                return
            if not self._signal(signal.SIGSTOP):
                return
            self.paused = True
            self._paused_at = time.monotonic()
            self.stops += 1

    def _resume(self) -> None:
        with self._lock:
            if not self.paused:
                return
            self._signal(signal.SIGCONT)
            self.paused = False
            if self._paused_at is not None:
                self._paused_total_s += time.monotonic() - self._paused_at
            self._paused_at = None
            self.resumes += 1

    def paused_s(self) -> float:
        with self._lock:
            extra = 0.0
            if self.paused and self._paused_at is not None:
                extra = time.monotonic() - self._paused_at
            return self._paused_total_s + extra

    def stop(self) -> None:
        """停监督线程并**保证**子进程不在 STOP 态（否则父进程一走就永远停着）。"""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(1.0, self.poll_s * 4))
        self._resume()

    def stats(self) -> dict:
        return {
            "enabled": bool(self.enabled and self._thread is not None),
            "poll_s": self.poll_s,
            "resume_s": self.resume_s,
            "stops": self.stops,
            "resumes": self.resumes,
            "paused_s": round(self.paused_s(), 3),
            "probe_errors": self.probe_errors,
        }


_finalize_sweep_done = False


def _orphan_finalizer_pids(script: str) -> list[int]:
    """残留收尾子进程的 pid（cmdline 命中脚本 **且** 已被 reparent 到 init）。

    只认 PPid==1 是关键：平台自己刚 spawn 的 worker 的 ppid 是本进程，绝不能被
    误杀；跨平台重启活下来（或被 SIGKILL 后 reparent）的孤儿才是要收口的对象。
    """
    pids: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        try:
            rows = subprocess.check_output(
                ["ps", "-Ao", "pid=,ppid=,args="], text=True, timeout=2)
        except (OSError, subprocess.SubprocessError):
            return pids
        for line in rows.splitlines():
            columns = line.split(maxsplit=2)
            if len(columns) == 3 and columns[1] == "1" and script in columns[2].split():
                pids.append(int(columns[0]))
        return pids
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as handle:
                cmdline = handle.read().decode("utf-8", "replace")
        except OSError:
            continue  # 进程刚退出/无权限：跳过，不是错误
        if script not in cmdline:
            continue
        ppid = -1
        try:
            with open(f"/proc/{entry}/status", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("PPid:"):
                        ppid = int(line.split()[1])
                        break
        except (OSError, ValueError, IndexError):
            continue
        if ppid == 1:
            pids.append(int(entry))
    return pids


def _continue_orphan_finalizers() -> int:
    """回收残留的收尾子进程（2026-09-15 起由「放行」改「回收」）。

    旧实现只发 SIGCONT 放行：平台每次重启都把上一代孤儿唤醒且**永不回收**，
    它们继续占 1.4GB 级 RSS、继续持 flock，一代代叠加——这正是 2026-09-15 现场
    15:00 收尾进程数冲到 19 的直接来源之一。新实现：孤儿先 SIGCONT（T 态进程
    收不到 SIGTERM，得先解停）+ SIGTERM，短暂宽限后 SIGKILL 收口。它们的包已由
    sweep_interrupted_recordings 标 error，不会被无声丢掉一份好回看。

    只在每个平台进程里扫一次（_finalize_sweep_done）；扫 /proc 很便宜，且只对
    ppid==1 下手，绝不误杀本进程刚拉起的 worker。
    """
    global _finalize_sweep_done
    if _finalize_sweep_done:
        return 0
    _finalize_sweep_done = True
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "record_finalize.py")
    pids = _orphan_finalizer_pids(script)
    if not pids:
        return 0
    reaped = 0
    for pid in pids:
        for sig in (signal.SIGCONT, signal.SIGTERM):
            try:
                if os.getpgid(pid) == pid:
                    os.killpg(pid, sig)
                else:
                    os.kill(pid, sig)
            except OSError:
                break
    # 宽限期等它们体面退出；仍活着的（卡在 D 态/无响应）用 SIGKILL 收口。
    time.sleep(min(2.0, max(0.2, 0.2 * len(pids))))
    for pid in pids:
        try:
            os.kill(pid, 0)
        except OSError:
            reaped += 1
            continue
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
            reaped += 1
        except OSError:
            pass
    return reaped


def _child_death_is_resource_exhaustion(error) -> bool:
    """收尾子进程是否死于资源耗尽（RLIMIT_AS 触顶 / 内核分配失败）。

    这类失败若在内联路径重试，等于把同一份内存压力原样搬进平台进程——平台
    进程是控制面，它被 OOM 放倒的代价（活动 run 失控、HTTP 全断、宿主连坐）
    远大于一次收尾延后。宁可如实报错，交给 defer/sweep 在更空闲的时机重编。
    判据只认子进程落盘的 error 文本里的明确信号，宁漏勿滥：普通异常照旧走
    内联兜底（那是历史承诺：宁可退回旧慢行为，也不丢回看视频）。"""
    text = str(error or "")
    lowered = text.lower()
    return ("MemoryError" in text
            or "cannot allocate memory" in lowered
            or "out of memory" in lowered)


def _encode_videos_in_subprocess(package_dir, samples, ctx, ended_ms,
                                 idle_probe=None):
    """MP4 编码 + JPEG 去重（+ native 索引）下沉到低优先级子进程，且让路给活动 run。

    事故 brain-8966b69c → brain-d514eff0：内联编码把上一个 run 的收尾整段压在
    下一个 run 上（~155s 单核软编码 + 4GB IO），导致下一 run 卡顿。子进程把编码
    从平台进程里剥离并压低调度优先级，活动 run 的 motion/VLA 路径优先获得 CPU。

    任何子进程异常（spawn 失败/超时/结果不可读）都回退内联路径：宁可退回旧
    慢行为，也不丢回看视频。返回 (videos, native_episode_path, error)。

    idle_probe：平台空闲判据（server._launch_idle_s 注入）。2026-09-11 实测
    「下一轮 run 压在上一轮收尾上」是快起快停卡顿的触发器，本函数在 spawn
    前先等平台空闲窗（见 _wait_for_finalize_window），并把等待/墙钟记账落
    ctx 供 manifest 复盘。"""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "record_finalize.py")
    prefix = "_bag_export" if ctx.get("bag_only") else "_finalize"
    job_path = os.path.join(package_dir, prefix + "_job.json")
    result_path = os.path.join(package_dir, prefix + "_result.json")
    job = {
        "package_dir": package_dir,
        "samples": samples,
        "task_id": ctx["task_id"],
        "instruction": ctx.get("instruction", ""),
        "started_ms": ctx.get("started_ms"),
        "ended_ms": ended_ms,
        "native_recording": _native_recording_flag(ctx) and not ctx.get("bag_only"),
        "record_video": bool(ctx.get("record_video")),
        "skip_encode": bool(ctx.get("skip_encode")),
        "recording_mode": ctx.get("recording_mode"),
        "prepare_source_previews": not ctx.get("bag_only"),
        "standard_bag_done": bool(ctx.get("standard_bag_done")),
        "defer_standard_bag": bool(ctx.get("defer_standard_bag")),
        # /diversity_data 随包业务标签（空值键不落）。
        "metadata": _standard_bag_metadata(ctx),
    }
    # 录制空窗口剪集（record_skip）：按样本丢帧 + 段内实测 fps 下发——子进程
    # 只按名单编码，不重推窗口。无剪时两键缺位；剪集吞全集时显式下发空名单，
    # 让视频面保持为空。
    video_samples, video_fps = _apply_video_skip(samples, ctx)
    if _record_skip_ranges(ctx) or any(s.get('simulation_clock') for s in samples):
        job["video_samples"] = video_samples
        if video_fps is not None:
            job["video_fps"] = video_fps
    gate, started_mono = _begin_finalize_window(ctx, idle_probe)
    # 资源档（2026-09-12 二改：与门解耦）。原来档位跟着「门这次开没开」走，于是
    # 一旦把门关掉（GATE_S=0，正在做的 A/B），编码就退回单核串行 + 绑核：实测
    # 103 样本编了 21s（~15fps，宽档同量级只需几秒），连跑时还排起 6 个 worker。
    # 档位要看的是「此刻平台忙不忙」——忙（活动 run / 锁被持有）才收窄，闲就放开：
    # 门只决定何时开始，编码期间又来 run 由 _FinalizeYielder 整进程 SIGSTOP 兜底。
    busy_now = False
    if idle_probe is not None:
        try:
            busy_now = float(idle_probe()) <= 0.0
        except Exception:  # noqa: BLE001 - 判据坏了按不忙处理（与门同款兜底）
            busy_now = False
    threads = _FINALIZE_THREADS_BUSY if busy_now else _FINALIZE_THREADS_IDLE
    cpuset = _FINALIZE_CPUSET if busy_now else _FINALIZE_CPUSET_IDLE
    parallel = bool(_FINALIZE_PARALLEL_CAMERAS and not busy_now)
    child_env = os.environ.copy()
    child_env["CEREBELLUM_FINALIZE_THREADS"] = str(threads)
    child_env["CEREBELLUM_FINALIZE_PARALLEL_CAMERAS"] = "1" if parallel else "0"
    if cpuset:
        child_env["CEREBELLUM_FINALIZE_CPUSET"] = cpuset
    else:
        child_env.pop("CEREBELLUM_FINALIZE_CPUSET", None)
    _continue_orphan_finalizers()
    proc = None
    yielder = _FinalizeYielder(proc, idle_probe)
    child_applied: dict = {}
    # 并发硬闸（见 _FINALIZE_MAX_WORKERS 的事故注释）：门/backlog/flock 都是
    # 「什么时候开始」的判据，这里才是「平台里同时存在几个 worker」的硬边界。
    worker_slot = _finalize_workers_sem.acquire(timeout=_FINALIZE_WORKER_WAIT_S)
    try:
        if not worker_slot:
            return (None, None,
                    "finalize worker busy; deferred to a later finalize")
        _write_manifest(job_path, job)
        attempt = 0
        while True:
            attempt += 1
            try:
                proc = subprocess.Popen(
                    [sys.executable, script, job_path, result_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=child_env,
                    start_new_session=True,
                )
            except Exception as exc:  # noqa: BLE001
                if ctx.get("bag_only"):
                    return (None, None, f"bag worker spawn: {type(exc).__name__}: {exc}")
                if idle_probe is not None:
                    return (None, None, f"finalize worker spawn failed; source files retained: {exc}")
                return _encode_videos_inline(
                    package_dir, samples, ctx, ended_ms,
                    f"spawn failed: {type(exc).__name__}: {exc}")
            yielder = _FinalizeYielder(proc, idle_probe, process_group=True).start()
            spawned_mono = time.monotonic()
            timed_out = False
            while True:
                try:
                    proc.wait(timeout=1.0)
                    break
                except subprocess.TimeoutExpired:
                    # 挂起期间不计入超时：收尾是被推迟，不是卡死（否则连跑场景下
                    # 每个包都会踩满 1800 s 然后回退到更重的内联编码）。
                    if (time.monotonic() - spawned_mono
                            > _FINALIZE_TIMEOUT_S + yielder.paused_s()):
                        timed_out = True
                        break
            if timed_out:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait()
                return (None, None, "finalize worker timed out; source files retained")
            result = {}
            try:
                result = json_store.read_dict(result_path) or {}
            except (OSError, ValueError):
                result = {}
            child_applied["cpuset"] = result.get("cpuset")
            child_applied["sched"] = result.get("sched")
            child_applied["parallel"] = result.get("parallel", parallel)
            child_applied["chunks"] = result.get("chunks")
            child_applied["peak_rss_kb"] = result.get("peak_rss_kb")
            if bool(result.get("deferred")) or proc.returncode == 3:
                # 子进程主动让位（flock 未拿到）：**绝不回退内联**（那等于把
                # 编码拉回平台进程抢内存），持槽排队重试；重试用尽如实报延后，
                # 由后续收尾或平台重启时的 sweep 继续推进——收尾不丢靠队列，
                # 不靠并排开编。2026-09-15 现场 19 并发就是这么来的。
                if attempt > _FINALIZE_DEFER_RETRIES:
                    return (None, None,
                            f"finalize deferred after {attempt} attempts: "
                            f"{result.get('error') or 'slot busy'}")
                time.sleep(_FINALIZE_DEFER_SLEEP_S)
                continue
            if proc.returncode == 0 and isinstance(result.get("videos"), dict):
                # 标准 bag 记账（子进程在去重前已导出）：失败也带 error 字段，
                # 照样记账——manifest 需要看得见「导了但失败」与「根本没导」的区别。
                if isinstance(result.get("standard_bag"), dict):
                    ctx["standard_bag"] = result["standard_bag"]
                return (result.get("videos"), result.get("native_episode"),
                        result.get("error") or "")
            worker_error = result.get("error") or f"worker rc={proc.returncode}"
            if ctx.get("bag_only"):
                return (None, None, worker_error)
            if _child_death_is_resource_exhaustion(worker_error):
                # 资源型死亡绝不内联重试（见 helper 注释）：如实报延后，包保持
                # 可重编状态，由 sweep/defer 队列在空闲窗重编。
                return (None, None,
                        "finalize worker died of memory pressure "
                        f"(not retried inline): {worker_error}")
            if idle_probe is not None:
                return (None, None, f"finalize worker failed; source files retained: {worker_error}")
            return _encode_videos_inline(
                package_dir, samples, ctx, ended_ms, worker_error)
    finally:
        if worker_slot:
            _finalize_workers_sem.release()
        # 收尾墙钟/返回码落 ctx（落 manifest）+ 放掉在飞计数：无论走哪条返回
        # 路径（含 spawn 失败/超时回退）都必须收口，否则下一轮的让路判据会被
        # 一个永远减不掉的计数卡住。
        _finish_finalize_window(
            ctx, started_mono, proc, gate=gate, threads=threads,
            cpuset=cpuset or None,
            cpuset_applied=child_applied.get("cpuset"),
            scheduler=child_applied.get("sched"),
            parallel=child_applied.get("parallel"),
            chunks=child_applied.get("chunks"),
            peak_rss_kb=child_applied.get("peak_rss_kb"),
            yield_stats=yielder.stats())
        # 任务/结果文件是内部握手介质，不进可下载 zip。
        for temp_path in (job_path, result_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
        # 收尾落盘 = 磁盘又涨了一格，顺手做一次水位检查（后台线程，绝不
        # 阻塞收尾返回路径；14437 磁盘 94% 的教训见 enforce_…watermark 注释）。
        try:
            _watermark_check_async()
        except Exception:  # noqa: BLE001 - 后台检查失败不影响收尾结果
            pass


def _is_zip_excluded(package_dir, path) -> bool:
    """下载 zip 打包时跳过的包内文件：包根的标准 bag .tar 只留盘上一份。

    为什么（2026-09-11 磁盘盘点）：tar 里的像素是**逐帧独立 JPEG**（帧内压缩），
    同样三路画面 mp4 只有 64 MB、tar 有 728 MB（11.3x）——而 zip 是操作员的回看
    下载件、tar 是训练侧导出物，各有各的取用面。原先 os.walk 把包目录整个塞进
    zip，等于同一批字节在包里存两份：实测 1593 MB 的包有 751 MB 是这份重复
    （47%），全库 22 个带 bag 的包合计 1.6 GB。

    只排包根的 *.tar：子目录里的 tar（若将来有）照旧打进去——一条新规则不该
    顺手把行为改宽。tar 本身不动，仍在包目录里供上传/单独取用。

    第二个来源（2026-10-26 包体积）：``frames/sample-<ts>-<seq>/sample.json``。
    每样本的 state/图像元数据在 **state.json 的 samples[] 与 native_episode.json
    里已各有一份**（前者是回放/校验/轨迹导出的读取面，后者是逐帧索引），包内
    第三份只让 2 分钟的 run 多出 8 MB、9 万个目录条目。包内文件本身不动（回看
    帧面菜单按路径读它），zip 里只留 state.json 这一份权威拷。"""
    text = str(path)
    if text.endswith(".tar"):
        return (os.path.dirname(os.path.abspath(text))
                == os.path.abspath(package_dir))
    return (os.path.basename(text) == "sample.json"
            and os.path.basename(os.path.dirname(os.path.abspath(text)))
            .startswith("sample-"))


_download_idle_probe = None


class ArchiveBusy(RuntimeError):
    pass


def set_download_idle_probe(probe):
    global _download_idle_probe
    _download_idle_probe = probe


def _build_package_zip(package_dir, zip_path, *, include_all: bool = False, replay: bool = False) -> list[str]:
    """把包目录打成下载 zip；返回被排除的相对路径（落 manifest 可对账）。

    ``include_all=True`` 是操作员明确要的「完整回放包」：把标准 ROS2 bag
    .tar、帧级 sample.json 一起带上，并跳过包根已有的 .zip 下载件（避免把
    上一个下载 zip 再套一层）。默认仍用小 zip，供普通回看下载。"""
    excluded: list[str] = []
    package_dir_abs = os.path.abspath(package_dir)
    represented_jpegs = {
        jpeg for _, _, jpeg, video in standard_bag.CAMERA_SPECS
        if os.path.isfile(os.path.join(package_dir, video))
        and os.path.getsize(os.path.join(package_dir, video)) > 0
    } if replay else set()
    pace = standard_bag.ArchivePacer()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for root, _, files in os.walk(package_dir):
            for name in files:
                path = os.path.join(root, name)
                if path == zip_path:
                    continue
                if os.path.dirname(os.path.abspath(path)) == package_dir_abs:
                    # Download artifacts live at the package root; never nest a
                    # previous zip (small or full) inside another download.
                    if name.lower().endswith(".zip") or ".zip.interrupted-" in name:
                        continue
                    if name in (_FINALIZE_STANDARD_BAG_NAME, _FINALIZE_PROGRESS_NAME,
                                _FINALIZE_TAIL_NAME) or name.startswith("_bag_export") or name.endswith(".tar.part"):
                        continue
                if replay:
                    in_sample = os.path.basename(root).startswith("sample-") and (
                        os.path.dirname(os.path.abspath(root)) == os.path.join(package_dir_abs, "frames"))
                    if ((in_sample and (name.endswith((".lz4", ".h264")) or name in represented_jpegs))
                            or (os.path.abspath(root) == package_dir_abs and name.endswith(".tar"))):
                        excluded.append(os.path.relpath(path, package_dir))
                        continue
                elif include_all:
                    pass
                elif _is_zip_excluded(package_dir, path):
                    excluded.append(os.path.relpath(path, package_dir))
                    continue
                try:
                    empty = os.path.getsize(path) == 0
                except OSError:
                    empty = False
                if empty:
                    # 样本目录在 JPEG 去重后只剩一个空壳（目录本身不进 zip）：
                    # 没有内容的条目只会让下载包里多几万个空目录。
                    continue
                relative = os.path.relpath(path, package_dir)
                compression = (zipfile.ZIP_STORED if name.lower().endswith(
                    (".jpg", ".jpeg", ".mp4", ".lz4", ".tar")) else zipfile.ZIP_DEFLATED)
                info = zipfile.ZipInfo.from_file(path, relative)
                info.compress_type = compression
                with open(path, "rb") as source, archive.open(info, "w") as output:
                    while chunk := source.read(1024 * 1024):
                        while _download_idle_probe is not None and _download_idle_probe() <= 0:
                            time.sleep(.10)
                        output.write(chunk)
                        pace()
    return sorted(excluded)


def _full_package_zip_path(package_dir, task_id):
    return os.path.join(package_dir, f"{task_id}-full.zip")


def _download_package_name(task_id, package_dir, *, suffix=""):
    """下载文件名 = 外部任务名 ``xr-harness-<id>``（由内部 run id 映射）。

    现场约定的下载名是 ``xr-harness-ec15ffba8885`` 这种外部任务 ID，而不是
    instruction 文本或内部 ``run-`` ID：把 ``run-`` 统一替换成 ``xr-harness-``，
    已经是 ``xr-harness-`` 的原样保留。只做最小文件名清洗，绝不产生空文件名。
    """
    raw = str(task_id or "").strip()
    if raw.startswith("run-"):
        raw = "xr-harness-" + raw[len("run-"):]
    elif not raw.startswith("xr-harness-"):
        raw = "xr-harness-" + raw
    # RFC/Windows/POSIX 文件名的共同禁区；中文标点保留。
    raw = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", raw)
    raw = re.sub(r"\s+", " ", raw).strip(" .")
    if len(raw) > 80:
        raw = raw[:80].rstrip(" .")
    return f"{raw or 'xr-harness-' + str(task_id)}{suffix}.zip"


_DOWNLOAD_LOCKS = tuple(threading.Lock() for _ in range(32))


def _ensure_full_package_zip(package_dir, task_id, *, replay=False):
    """Build and cache either the replay ZIP or the complete download."""
    target = (os.path.join(package_dir, f"{task_id}-replay.zip") if replay
              else _full_package_zip_path(package_dir, task_id))
    manifest_path = os.path.join(package_dir, "manifest.json")
    lock = _DOWNLOAD_LOCKS[hash(os.path.abspath(target)) % len(_DOWNLOAD_LOCKS)]
    with lock:
        for _ in range(3):
            before = os.stat(manifest_path)
            manifest = json_store.read_dict(manifest_path) or {}
            if (manifest.get("status") in ("ready", "error")
                    and os.path.isfile(target)
                    and os.stat(target).st_mtime_ns >= before.st_mtime_ns):
                return target
            # A sibling staging file cannot be recursively archived. Readers
            # only ever see a completed ZIP, even on disk-full/worker failure.
            temporary = os.path.join(os.path.dirname(os.path.abspath(package_dir)),
                                     f".download-{uuid.uuid4().hex}.tmp")
            if _download_idle_probe is not None and _download_idle_probe() <= 0:
                raise ArchiveBusy("机器人正在执行，空闲时可生成回放 ZIP")
            if not _finalize_workers_sem.acquire(blocking=False):
                raise ArchiveBusy("后台正在处理归档，请稍后重试")
            try:
                if replay:
                    _build_package_zip(package_dir, temporary, replay=True)
                else:
                    _build_package_zip(package_dir, temporary, include_all=True)
                after = os.stat(manifest_path)
                if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                    continue
                os.replace(temporary, target)
                return target
            finally:
                _finalize_workers_sem.release()
                _remove_quiet(temporary)
        raise RuntimeError("recording manifest changed while building download; retry")


# 收尾尾部快照（collect→finalize 的交接面）：collect 在 run 线程里把只在活 ctx
# 里有、而 finalize 需要的字段落进包内这个文件；finalize（队列 worker 或同步路径
# 的 _finalize_rebuild_ctx）据此重建。完成时随 _finalize_progress.json 一起删除。
_FINALIZE_TAIL_NAME = "_finalize_tail.json"


def _write_finalize_tail(package_dir, ctx, *, loop_rc, ended_ms, stop_errors):
    """collect→finalize 交接快照（尽力而为，失败只记日志——队列侧 rebuild 兜底）。"""
    try:
        _write_manifest(os.path.join(package_dir, _FINALIZE_TAIL_NAME), {
            "loop_rc": loop_rc,
            "ended_ms": ended_ms,
            "stop_errors": list(stop_errors or []),
            "replay_superseded_by": ctx.get("replay_superseded_by"),
            "record_skip_windows": ctx.get("record_skip_windows"),
            # 队列侧 auto_upload / 溯源对（card/operator 快照在 collect 时已定格，
            # rebuild 也从 manifest 读——这里多存一份是崩窗兜底）。
            "motion_addr": ctx.get("motion_addr"),
            "record_vendor": bool(ctx.get("record_vendor")),
            "record_device": bool(ctx.get("record_device")),
            "device_recording": ctx.get("device_recording", {}),
            "platform_capture": bool(ctx.get("platform_capture")),
            "platform_recording": ctx.get("platform_recording", {}),
            "recording_policy": ctx.get("recording_policy", {}),
            "capture_replay": bool(ctx.get("capture_replay")),
            "auto_upload": bool(ctx.get("auto_upload")),
            "card_id": ctx.get("card_id"),
            "card_snapshot": ctx.get("card_snapshot"),
            "operator_id": ctx.get("operator_id"),
            "grounding_id": ctx.get("grounding_id"),
        })
    except (OSError, ValueError) as exc:
        print(f"[finalize-tail] write failed for {ctx.get('task_id')}: {exc}",
              flush=True)


def _recording_collect(ctx, log_path, watch_log_path, exit_path, loop_rc):
    """Collect platform-owned observations and archive task logs.

    New tasks write observations directly below the platform package while the
    run is active.  The old device export path remains only for an in-flight
    legacy context carrying ``recording_token``.  Video encoding and package
    creation remain in the finalize worker.
    """
    package_dir = ctx["package_dir"]
    # The finalizer now owns this task/package generation.  Mark it before any
    # blocking collect step so a same-task rerun arriving after motion admission
    # release is rejected instead of deleting the package being collected.
    generation = _recording_generation_token(ctx)
    if ctx.get('_clock_owner'):
        # An exceptional rollback missed the admission-held freeze. Never read
        # a later task's world counter during asynchronous collection.
        recording_clock.freeze(ctx, missing_boundary=True)
    if generation:
        _recording_generation_finalize_start(ctx["task_id"], generation)
    # 发射失败回滚路径无冻结：这里兜底翻牌（正常收割路径 freeze 已翻过，
    # 幂等）。编码是收尾的长头，期间的包必须可观察为「收尾中」。
    _manifest_mark_finalizing(package_dir, ctx.get("freeze_ms") or int(time.time() * 1000))
    stop_errors = list(ctx.get("freeze_errors") or [])
    # 冻结路径的后台 StopRecord（厂商压缩等待 ≤20s + RPC 超时 45s）在此收口：
    # 归位/收割链早已并行跑完，这里通常只需毫秒级 join。
    thread = ctx.pop("_vendor_stop_thread", None)
    if thread is not None:
        thread.join(timeout=70.0)
        if thread.is_alive():
            stop_errors.append("vendor record stop: background thread still alive")
    # 后台线程的失败落在 ctx（见 _recording_freeze 注释），此刻线程已收口。
    vendor_stop_error = ctx.pop("vendor_stop_error", None)
    if vendor_stop_error:
        stop_errors.append(vendor_stop_error)
    ended_ms = int(ctx.get("freeze_ms") or time.time() * 1000)
    # Normally _recording_freeze() only froze the sampler and kept it in ctx.
    # This is the first blocking step (after motion admission release): join
    # the worker/receivers, flush consumed states and snapshot committed
    # samples.  Keep the old stop() fallback for rollback/legacy contexts.
    recorder = ctx.pop("platform_recorder", None)
    legacy_stopped = bool(ctx.pop("_legacy_recorder_stopped", False))
    writer_stopped = recorder is None or legacy_stopped
    if recorder is not None:
        finish = getattr(recorder, "finish", None)
        try:
            if callable(finish):
                ctx["platform_recording"] = finish()
                writer_stopped = (
                    (ctx.get("platform_recording") or {}).get(
                        "worker_stopped", True) is not False)
            else:
                ctx["platform_recording"] = recorder.stop()
                writer_stopped = True
        except Exception as exc:  # noqa: BLE001
            stop_errors.append(
                f"platform recording finish: {type(exc).__name__}: {exc}")
    if generation and writer_stopped:
        _recording_generation_writer_done(ctx["task_id"], generation, True)
    if (ctx.get("action_buffer") is not None
            or isinstance((ctx.get("platform_recording") or {}).get(
                "action_capture"), dict)):
        try:
            report = (ctx.get("platform_recording") or {}).get("action_capture")
            if not isinstance(report, dict):
                report = ctx["action_buffer"].report(ended_ms=ended_ms)
            ctx["action_execution"] = report
        except Exception as exc:  # noqa: BLE001 - metadata failure is visible
            ctx["action_execution_error"] = f"{type(exc).__name__}: {exc}"
    if ctx.get("recording_token"):
        stub, timeout = _context_stub(ctx, 45.0)
        if ctx.get("recording_token") and not ctx.get("vendor_stop"):
            # 无冻结（发射失败回滚）且厂商 bag 还在跑：同步停（原路径）。
            try:
                stopped = stub.StopRecord(
                    StopRecordRequest(
                        request_id=f"{ctx['task_id']}-record-stop",
                        recording_token=ctx["recording_token"],
                        wait_for_idle_timeout_s=20.0,
                    ),
                    timeout=timeout,
                )
                ctx["vendor_stop"] = {
                    "ok": stopped.ok,
                    "bag_name": stopped.bag_name,
                    "compression_observed": stopped.compression_observed,
                    "record_failed_topics": list(stopped.record_failed_topics),
                    "recorder_error": stopped.recorder_error,
                    "status": stopped.status.status_name,
                }
            except Exception as exc:
                stop_errors.append(f"vendor record stop: {type(exc).__name__}: {exc}")
    if ctx.get("platform_trajectory_id"):
        trajectory_replay.finish(ctx["task_id"], ctx["platform_trajectory_id"])
    ctx["replay_stop"] = {"source": "platform_state_history", "running": False}
    _archive_task_files(ctx, log_path, watch_log_path, exit_path)
    ctx["record_skip_windows"] = _compute_record_skip_windows(ctx, ended_ms, stop_errors)
    native_recording = (
        str((ctx.get("vendor_record") or {}).get("record_backend") or "")
        == "native"
    )
    native_package = native_recording and bool(ctx.get("record_video"))
    samples = []
    if ctx.get("platform_recording"):
        try:
            metadata = ctx["platform_recording"]
            sample_root = Path(metadata["sample_root"])
            ctx["sample_root"] = str(sample_root)
            samples = _copy_task_frames(ctx, ended_ms,
                                        trajectory_source="platform_observation_state")
            expected = int(metadata.get("sample_count", 0))
            if len(samples) != expected:
                raise RuntimeError(
                    f"incomplete platform sample import: {len(samples)}/{expected}")
            if (ctx.get("recording_mode") == "collection"
                    and (metadata.get("data_integrity") or {}).get("status") == "incomplete"):
                stop_errors.append("training capture has missing frames or state; see data_integrity")
            if ctx.get("record_video") and not samples:
                stop_errors.append("平台录制没有生成可回放的样本")
            partial = [path for path in sample_root.glob('sample-*')
                       if path.is_dir() and not (path/'sample.json').is_file()]
            if metadata.get("worker_stopped") is False:
                stop_errors.append("platform recording: archive worker stop timed out; capture retained")
            elif partial or metadata.get("error_count", 0):
                stop_errors.append("platform recording: partial capture retained: " +
                                   str(metadata.get("last_error") or "uncommitted samples"))
            else:
                shutil.rmtree(sample_root.parent, ignore_errors=True)
        except Exception as exc:  # noqa: BLE001
            stop_errors.append(
                f"platform recording import: {type(exc).__name__}: {exc}")
    if ctx.get("record_device") and ctx.get("recording_token"):
        try:
            if not (ctx.get("vendor_stop") or {}).get("ok"):
                raise RuntimeError("System0 recording stop was not confirmed")
            stub, _ = _context_stub(ctx, 5.0)
            metadata, sample_root = device_recording.collect(
                stub, ctx["recording_token"], ctx["task_id"], package_dir)
            ctx["device_recording"] = metadata
            ctx["sample_root"] = str(sample_root)
            # Device timestamps must not be truncated using the platform's clock.
            samples = _copy_task_frames(ctx, int(metadata["ended_at_unix_ms"]),
                                        trajectory_source="system0_recording_state")
            if len(samples) != int(metadata.get("sample_count", 0)):
                raise RuntimeError("incomplete System0 sample import")
            shutil.rmtree(sample_root.parent)
        except Exception as exc:
            stop_errors.append(f"System0 recording export: {type(exc).__name__}: {exc}")
    # state.json 提前到 collect 末尾（原在编码后）：内容（samples / vendor /
    # replay / freeze 块）与编码输出零依赖；落盘后队列侧 rebuild 有完整输入。
    samples = native_simulation_video.annotate(samples, package_dir)
    _write_manifest(os.path.join(package_dir, "state.json"), {
        "samples": samples,
        **({"recording_clock": recording_clock.metadata(package_dir)}
           if recording_clock.metadata(package_dir) else {}),
        "device_recording": ctx.get("device_recording", {}),
        "platform_recording": ctx.get("platform_recording", {}),
        **({"action_execution": ctx["action_execution"]}
           if isinstance(ctx.get("action_execution"), dict) else {}),
        **({"action_execution_error": ctx["action_execution_error"]}
           if ctx.get("action_execution_error") else {}),
        "platform_recording_error": ctx.get("platform_recording_error", ""),
        "recording_policy": ctx.get("recording_policy", {}),
        "frame_collection": ctx.get("frame_collection", {}),
        "vendor_record": ctx.get("vendor_record", {}),
        "vendor_stop": ctx.get("vendor_stop", {}),
        "replay_start": ctx.get("replay_start", {}),
        "replay_stop": ctx.get("replay_stop", {}),
        **({"native_recording": {
            "schema": "xr-native-episode",
            "schema_version": 1,
            "episode": "native_episode.json",
            "video_source": "ReplayStore",
           }} if native_package else {}),
        # 冻结记账（正常收割路径）：判定生效即停采样/停 bag 的时刻与最后样本。
        **({"freeze_ms": ctx["freeze_ms"]}
           if ctx.get("freeze_ms") is not None else {}),
        **({"replay_freeze": ctx["replay_freeze"]}
           if ctx.get("replay_freeze") else {}),
        # F3.5 对抗评审修复：freeze 时点包内 trajectory.jsonl 的权威拷贝时刻
        # （晚于此的共享文件覆盖不再影响本包）。
        **({"trajectory_archived_ms": ctx["trajectory_archived_ms"]}
           if ctx.get("trajectory_archived_ms") else {}),
    })
    # collect→finalize 交接快照：队列侧据此重建 ctx 尾部字段。
    _write_finalize_tail(package_dir, ctx, loop_rc=loop_rc, ended_ms=ended_ms,
                         stop_errors=stop_errors)
    # collect 的产出一部分直接进 ctx（_finalize_package 读 ctx），一部分
    # 返回给同步调用方核对；把 collect 决定的键就地写回，保持 ctx 单一形状。
    ctx["loop_rc"] = loop_rc
    ctx["ended_ms"] = ended_ms
    ctx["stop_errors"] = stop_errors
    ctx["samples"] = samples
    ctx["native_recording"] = native_recording
    ctx["native_package"] = native_package
    return ended_ms, stop_errors, samples, native_recording, native_package


def _finalize_package(ctx, takeover_summary, idle_probe=None):
    """收割链的重头（分钟级）：编码 + zip + manifest 定稿 + tar/上传入队。

    原 _recording_finish 的 2625-2830 整段搬移；ctx 由两条路径供给——同步路径
    _recording_finish 直接传活 ctx，队列路径 _finalize_rebuild_ctx 从包内
    manifest/state.json/_finalize_tail.json 重建。video_mode/skip_encode 在此
    （drain 时）求值而非 collect 时——与 encode_pending_video 的重建语义一致。

    返回最终 manifest dict（与原 _recording_finish 返回值同形状）。"""
    package_dir = ctx["package_dir"]
    ended_ms = int(ctx["ended_ms"])
    stop_errors = list(ctx.get("stop_errors") or [])
    native_recording = bool(ctx.get("native_recording"))
    native_package = bool(ctx.get("native_package"))
    samples = ctx.get("samples") or []
    loop_rc = ctx.get("loop_rc")
    # 视频档位：defer = 不转码（见 _record_video_mode）。
    ctx["video_mode"] = "eager" if ctx.get("recording_mode") == "log" else _record_video_mode()
    ctx["skip_encode"] = ctx["video_mode"] == "defer"
    if ctx.get("record_video"):
        # 编码 + JPEG 去重 + native 索引下沉到低优先级子进程（事故
        # brain-8966b69c → brain-d514eff0 的卡顿根因修复）。帧样本已由
        # _recording_collect 拷进包（samples 取 ctx），这里只消费包内副本。
        videos, native_episode, encode_error = _encode_videos_in_subprocess(
            package_dir, samples, ctx, ended_ms, idle_probe=idle_probe)
        if native_episode:
            ctx["native_episode"] = native_episode
        if encode_error:
            stop_errors.append(encode_error)
        # 编码器本身失败（最常见：镜像没带 opencv）也要进 errors——任务历史
        # 与回看页读的是 errors；只写 manifest.videos 的话用户看到的是「录了
        # 视频但哪儿都打不开」，且没有一句解释。
        encode_failure = (videos or {}).get("error") if isinstance(videos, dict) else None
        if isinstance(encode_failure, str) and encode_failure:
            stop_errors.append(f"视频编码失败：{encode_failure}")
        # 对齐前置闸（2026-11-08 run-e72307eec6f4）：VFR 因重复 PTS 静默回退
        # CFR 后，声明轴 index 只与自己自洽，与剪窗后的样本时刻差了整段暂停
        # 时长，但包仍被标 ready。这里用 frame_sample_ms + 剪窗独立重算
        # 「压缩样本轴」，与声明轴逐帧对账；超 1ms 直接进 errors，状态翻 error。
        # 没有 frame_sample_ms 的老包/桩记为 unchecked，不阻断收尾（解码级验收
        # 由 cerebellum/tools/acceptance/audit_video_timeline.py 负责）。
        alignment = _video_alignment_report(videos, _record_skip_ranges(ctx))
        ctx["video_alignment"] = alignment
        if alignment.get("checked") and not alignment.get("ok"):
            parts = []
            for camera in alignment.get("failures") or []:
                entry = (alignment.get("cameras") or {}).get(camera) or {}
                reason = ((entry.get("vfr_fallback") or {}).get("reason")
                          if isinstance(entry.get("vfr_fallback"), dict) else "")
                parts.append(
                    f"{camera} max={entry.get('max_error_ms')}ms"
                    + (f" vfr_fallback={reason}" if reason else ""))
            stop_errors.append(
                "视频时间轴对齐失败（声明轴 vs 压缩样本轴 > "
                f"{alignment.get('tolerance_ms')}ms）：" + "; ".join(parts))
        # 待机窗不再恢复（2026-09-11「待机回放不再常开」）：冻结时刻起的采样已停，
        # 收割拷帧读的是盘上留存样本，拷完就让它保持停止——待机期零写入。
        # Sampling belongs to the completed task; no idle robot replay window is restarted.
        if not native_recording and ctx.get("record_vendor"):
            # Legacy vendor bag integrity check (StopRecord waits for IDLE).
            # Native packages have no vendor queue to query; their authoritative
            # assets are the MP4s/state index written by the finalize worker.
            ctx["vendor_bag_check"] = _check_vendor_bag(ctx)
    else:
        videos = {}
    mode = ctx.get("recording_mode")
    if mode == "collection" and not (ctx.get("standard_bag") or {}).get("ok"):
        stop_errors.append("training bag: " + ((ctx.get("standard_bag") or {}).get("error")
                                                or "no exportable samples"))
    if mode == "log":
        missing = [camera for camera in RECORD_CAMERA_FILES
                   if not ((videos or {}).get(camera) or {}).get("frames")
                   or not os.path.isfile(os.path.join(package_dir, camera + ".mp4"))]
        if missing:
            stop_errors.append("recording video missing: " + ", ".join(missing))
    takeover_summary_value = takeover_summary(ctx["task_id"])
    manifest = {
        "schema_version": 1,
        "task_id": ctx["task_id"],
        # Stable package identity across same-task reruns.  A stale finalizer
        # must not finalize a replacement package under the same task_id.
        "record_request_id": _recording_generation_token(ctx),
        "status": "ready" if not stop_errors else "error",
        "recording": True,
        "record_video": bool(ctx.get("record_video")),
        **({"bag_export": {"mode": "on_demand"}} if ctx.get("defer_standard_bag") else {}),
        "record_vendor": bool(ctx.get("record_vendor")),
        # 视频产出记账：mode=eager|defer，encoded 说明本包有没有 mp4。
        # defer 的包 encoded=false 且源帧保留，回看页回落逐帧。
        **({"video": {"mode": ctx.get("video_mode", "eager"),
                      "encoded": any(isinstance(value, dict) and value.get("frames", 0) > 0
                                     for key, value in (videos or {}).items()
                                     if key in ("front", "left", "right")),
                      **_record_skip_manifest_block(ctx),
                      **({"alignment": ctx["video_alignment"]}
                         if isinstance(ctx.get("video_alignment"), dict)
                         and (ctx["video_alignment"].get("checked")
                              or ctx["video_alignment"].get("failures"))
                         else {})}}
           if ctx.get("record_video") else {}),
        "instruction": ctx.get("instruction", ""),
        "task": ctx.get("task", ""),
        "detail": ctx.get("detail", ""),
        "cycles": ctx.get("cycles", 0),
        "started_at_unix_ms": ctx["started_ms"],
        "ended_at_unix_ms": ended_ms,
        **recording_link(ctx),
        **recording_clock.duration_fields(package_dir,
            max(0, ended_ms - ctx["started_ms"]) / 1000.0),
        "loop_rc": loop_rc,
        "grounding_id": ctx.get("grounding_id"),
        # 数采溯源对（批次 3b）：空则省略——见 _recording_start docstring。
        **({"card_id": ctx["card_id"]} if ctx.get("card_id") else {}),
        **({"card_snapshot": ctx["card_snapshot"]}
           if ctx.get("card_snapshot") else {}),
        **({"operator_id": ctx["operator_id"]} if ctx.get("operator_id") else {}),
        "device_recording": ctx.get("device_recording", {}),
        "platform_recording": ctx.get("platform_recording", {}),
        **({"action_execution": ctx["action_execution"]}
           if isinstance(ctx.get("action_execution"), dict) else {}),
        **({"action_execution_error": ctx["action_execution_error"]}
           if ctx.get("action_execution_error") else {}),
        "recording_policy": ctx.get("recording_policy", {}),
        "frame_collection": ctx.get("frame_collection", {}),
        "vendor_record": ctx.get("vendor_record", {}),
        "vendor_stop": ctx.get("vendor_stop", {}),
        # 厂商 bag 完整性对账（未勾选录制时省略整个键，保持旧 manifest 形状）。
        **({"vendor_bag": ctx["vendor_bag_check"]}
           if ctx.get("vendor_bag_check") else {}),
        **({"native_recording": {
            "schema": "xr-native-episode",
            "schema_version": 1,
            "episode": "native_episode.json",
            "video_source": "ReplayStore",
        }} if native_package else {}),
        # 云端 rosbag-parse 标准 bag（.tar，rosbag2）：成功/失败都记账
        # （{"ok": False, "error"} 与「没导」要能在 manifest 里分辨）。
        **({"standard_bag": ctx["standard_bag"]}
           if isinstance(ctx.get("standard_bag"), dict) else {}),
        "replay": {
            "start": ctx.get("replay_start", {}),
            "stop": ctx.get("replay_stop", {}),
            "restored": ctx.get("replay_restored", {}),
            "samples": len(samples),
            # 判定生效即冻结（症状 5 修复）：manifest.ended_at_unix_ms = 冻结
            # 时刻（≈ 判定生效），不再含收割链尾巴。旧包无此键（可分辨）。
            **({"freeze": ctx["replay_freeze"]} if ctx.get("replay_freeze") else {}),
            # 会话归属（事故 run-6afee5c1a4bf 复盘新增）：本 run 收割时回放
            # 会话已归下一 run → 记占用者；恢复/终态块相应缺省。
            **({"superseded_by": ctx["replay_superseded_by"]}
               if ctx.get("replay_superseded_by") else {}),
        },
        # 收尾让路记账（2026-09-11 快起快停卡顿修复）：进场等待窗口 + 实际墙钟。
        # 「下一轮 run 是否压在上一轮收尾上」从此逐包可对账（配合 run.json 的
        # started_at 就能算出重叠），不再靠宿主侧采样器猜。
        **({"finalize_gate": ctx["finalize_gate"]}
           if ctx.get("finalize_gate") else {}),
        **({"finalize_timeline": ctx["finalize_timeline"]}
           if ctx.get("finalize_timeline") else {}),
        "videos": videos,
        **({'native_exposure': json_store.read_dict(os.path.join(package_dir, 'native_exposure.json'))}
           if os.path.isfile(os.path.join(package_dir, 'native_exposure.json')) else {}),
        "takeover": takeover_summary_value,
        "files": {
            "vla_log": "vla.log",
            "watcher_log": "watcher.log",
            "mail": "mail.jsonl",
            "state": "state.json",
            **({"recording_clock": "recording_clock.json",
                "recording_clock_samples": "recording_clock.jsonl"}
               if recording_clock.metadata(package_dir) else {}),
            # Presence is conditional: older archives legitimately lack it.
            **({"plan_updates": "plan_updates.jsonl"}
               if os.path.exists(os.path.join(
                   package_dir, "plan_updates.jsonl")) else {}),
            **({"device_recording": "system0/recording.json"}
               if ctx.get("device_recording") else {}),
            **({"native_episode": "native_episode.json"}
               if os.path.exists(os.path.join(
                   package_dir, "native_episode.json")) else {}),
            **({"standard_bag_tar":
                (ctx.get("standard_bag") or {}).get("file")}
               if isinstance(ctx.get("standard_bag"), dict)
               and (ctx.get("standard_bag") or {}).get("file") else {}),
            **({"takeover_log": "takeover.jsonl"}
               if os.path.exists(os.path.join(package_dir, "takeover.jsonl"))
               else {}),
            **({"measured_trajectory": "measured_trajectory.jsonl"}
               if os.path.isfile(os.path.join(package_dir, "measured_trajectory.jsonl")) else {}),
            **({"trajectory_branches": "trajectory_branches.jsonl"}
               if os.path.isfile(os.path.join(package_dir, "trajectory_branches.jsonl")) else {}),
            **({"takeover_trajectory": "takeover_trajectory.jsonl"}
               if os.path.exists(os.path.join(
                   package_dir, "takeover_trajectory.jsonl")) else {}),
            # F3.5/F3.7: 底层真值轨迹与 robot_rpc 事件日志（存在才列出）。
            **({"trajectory": "trajectory.jsonl"}
               if os.path.exists(os.path.join(
                   package_dir, "trajectory.jsonl")) else {}),
            **({"robot_rpc_log": "robot_rpc.jsonl"}
               if os.path.exists(os.path.join(
                   package_dir, "robot_rpc.jsonl")) else {}),
            # F5.3: 语音链路台账（录音窗口/识别透传），存在才列出。
            **({"asr_markers": "asr_markers.jsonl"}
               if os.path.exists(os.path.join(
                   package_dir, "asr_markers.jsonl")) else {}),
            **({"asr_used": "asr_used.jsonl"}
               if os.path.exists(os.path.join(
                   package_dir, "asr_used.jsonl")) else {}),
            **({"grounding": "grounding/manifest.json"} if ctx.get("grounding_id") else {}),
            "download": os.path.basename(_full_package_zip_path(package_dir, ctx["task_id"])),
        },
        "errors": stop_errors,
    }
    # 数据质量校验（对照厂商 6 类 validator；帧数/语义/静态/采样率/标准 bag）：
    # best-effort —— 校验失败绝不能让一个已经录好的包回滚，所以整段吞异常、
    # 只在成功时把结果并进 manifest（validators.validate_package 自己也不抛）。
    try:
        import validators as _validators
        validation = _validators.validate_package(
            package_dir, task_id=ctx["task_id"], manifest=manifest)
        if isinstance(validation, dict):
            manifest["validation"] = validation
    except Exception:  # noqa: BLE001 - 校验是增强，不是收尾的前置条件
        pass
    # 下载入口按需打包。收尾只发布数据和清单。
    _write_manifest(os.path.join(package_dir, "manifest.json"), manifest)
    if mode == "log" and manifest["status"] == "ready":
        try:
            _prune_log_frames(package_dir, samples)
        except OSError as exc:
            manifest["status"] = "error"
            manifest["errors"].append(f"log frame cleanup: {exc}")
            _write_manifest(os.path.join(package_dir, "manifest.json"), manifest)
    # 收尾进度文件与 collect 交接快照的使命到此为止：manifest 已翻 ready，
    # _recording_manifest 不再读它们；留着只会跟着进包/进 zip。
    _remove_quiet(os.path.join(package_dir, _FINALIZE_PROGRESS_NAME))
    _remove_quiet(os.path.join(package_dir, _FINALIZE_TAIL_NAME))
    _remove_quiet(os.path.join(package_dir, _FINALIZE_STANDARD_BAG_NAME))
    # 包总字节落盘（任务历史「包大小」列）：/tasks 列表零成本直读，免走目录
    # 补算。完整 ZIP 由下载入口单独缓存。
    try:
        manifest["package_bytes"] = sum(
            os.lstat(os.path.join(root, name)).st_size
            for root, _dirs, files in os.walk(package_dir)
            for name in files)
        _write_manifest(os.path.join(package_dir, "manifest.json"), manifest)
    except OSError:
        pass
    try:
        _queue_automatic_recording_upload(ctx, manifest)
    except Exception:  # noqa: BLE001 - 入队失败不影响收尾
        pass
    return manifest


def _queue_automatic_recording_upload(ctx, manifest):
    if not ctx.get("auto_upload"):
        return
    if ctx.get("recording_mode") == "collection" and manifest.get("status") != "ready":
        return
    config, _ = standard_bag_upload.resolve_upload_config()
    if (config or {}).get("mode") not in ("oss", "sts", "presigned_url", "presigned_url_template"):
        return
    package_dir, task_id = ctx["package_dir"], ctx["task_id"]
    if ctx.get("defer_standard_bag"):
        import bag_export_queue
        bag_export_queue.request(task_id, package_dir, manifest, upload=True, unhold=False)
    elif _standard_bag_name(manifest):
        import upload_queue
        upload_queue.default_queue().enqueue_pending(package_dir, task_id=task_id)


def _recording_finish(ctx, log_path, watch_log_path, exit_path, loop_rc,
                      takeover_summary, idle_probe=None):
    """Archive the logs/mail slice into the package and mark it ready. The vendor bag,
    and video encoding only happen when the run asked for video; trajectory replay
    capture is stopped for every run because it is also used by takeover.

    正常收割路径在 finally 第一步已 _recording_freeze（判定生效即停采样/停
    bag）；本函数 join 后台 StopRecord 线程，读取平台采样统计。
    ended_ms 以冻结时刻为准——不再被 replay.latest_timestamp_unix_ms
    覆盖（那是尾巴最后一帧，正是「判定后多录 3~5s」的来源，见
    replay-alignment-audit.md 症状 5）。发射失败回滚路径无冻结，走原逻辑。

    ``takeover_summary``（参数传入，见模块头注释）：server 的
    _takeover_audit_summary——读 <run>/takeover.jsonl 生成接管会话摘要，嵌进
    最终 manifest 的 "takeover" 字段（收割路径与录制失败回滚路径各传一次）。

    收尾队列化（2026-09-16）后的本函数 = collect + 同步 finalize，行为与
    拆分前逐字一致（生产路径已换成 _recording_enqueue_finish，队列 worker 经
    _finalize_rebuild_ctx 走同一条 _finalize_package；本签名保留给测试与
    需要同步结果的调用方）。"""
    _recording_detach_action_observer(ctx)
    _recording_collect(ctx, log_path, watch_log_path, exit_path, loop_rc)
    try:
        return _finalize_package(ctx, takeover_summary,
                                 idle_probe=idle_probe or _download_idle_probe)
    finally:
        _recording_generation_finalize_end(
            ctx["task_id"], _recording_generation_token(ctx))


def _recording_enqueue_finish(ctx, log_path, watch_log_path, exit_path, loop_rc):
    """生产路径的收割入口：collect（秒级、run 线程内）+ 收尾入队（后台异步）。

    run 线程只做 _recording_collect——冻结收账、停厂商会话、归档、拷帧、
    state.json 与交接快照落盘；编码/zip/manifest 定稿/tar 导出（分钟级）交
    finalize_queue 的 worker（进程重启后队列仍在，sweep 会重排）。返回
    {"queued": True, "task_id": ...}；入队失败不抛——回落语义与收尾纪律一致
    （绝不让 run 线程因记账失败回滚），此时包停在 finalizing，由下次启动
    sweep 兜底重排。"""
    _recording_detach_action_observer(ctx)
    _recording_collect(ctx, log_path, watch_log_path, exit_path, loop_rc)
    task_id = ctx["task_id"]
    try:
        import finalize_queue
        finalize_queue.default_queue().enqueue(
            task_id, ctx["package_dir"],
            generation=_recording_generation_token(ctx))
        return {"queued": True, "task_id": task_id}
    except Exception as exc:  # noqa: BLE001 - 入队失败只打日志，包留 finalizing
        print(f"[finalize-queue] enqueue failed for {task_id}: "
              f"{type(exc).__name__}: {exc}", flush=True)
        return {"queued": False, "task_id": task_id,
                "error": "%s: %s" % (type(exc).__name__, exc)}


# 判定帧落盘的回看面（/runs/<task_id>/judge_frames/<file>）：文件名只认 watcher
# 落盘的形态——Link 的 seqNNNN_{front,left,right}.jpg、initial_front*.jpg；
# Wall Brain 十图额外有 seqNNNN_h3_* / seqNNNN_h15_* / seqNNNN_step_front.jpg；
# 以及 seqNNNN_prompt.txt（完整判定指令，纯文本）。
_JUDGE_FRAME_RE = re.compile(
    r"^((seq\d{4}_(front|left|right|h3_front|h3_left|h3_right|"
    r"h15_front|h15_left|h15_right|step_front)"
    r"|initial_front(_step\d+)?(_corr\d+)?)\.jpg"
    r"|seq\d{4}_prompt\.txt)$")
# 判定 seq 扫描只认图片判帧（prompt 文本是详情附属，不进 seq 集合——
# jpg 判帧未开时 seqNNNN 原图链接不该因 prompt 文本存在而造死链）。
_JUDGE_SEQ_JPG_RE = re.compile(r"^seq(\d{4})_(?:front|left|right)\.jpg$")


def _judge_frame_seqs(task_id):
    """<run>/judge_frames/ 里真实落盘的判定 seq 集合（int）或 None。

    回放时间线用它给 stop/mistake/candidate 等判定相关相位挂 seqNNNN 原图
    链接：目录存在 → 返回集合（可能为空——开了落盘目录但一张没写，judge 行
    也不造死链）；目录缺失/异常 → None（\"未知\"，构建侧退回旧行为按
    phase==watcher_judge 挂名，容忍历史包/未开落盘的死链由前端隐藏）。"""
    try:
        names = os.listdir(os.path.join(_run_dir(task_id), "judge_frames"))
    except (OSError, ValueError):
        return None
    seqs = set()
    for name in names:
        m = _JUDGE_SEQ_JPG_RE.match(name)
        if m:
            try:
                seqs.add(int(m.group(1)))
            except ValueError:
                continue
    return seqs


def _judge_frame_asset(path):
    """Return ("file", (abs_path, content_type, download)) | ("error", (code, payload))
    for the allowlisted judge-frame read surface; (None, None) when not the route."""
    parts = path.split("/")
    if len(parts) != 5 or parts[1] != "runs" or parts[3] != "judge_frames":
        return None, None
    task_id, name = parts[2], parts[4]
    if not _valid_task_id(task_id):
        return "error", (400, {"error": "invalid task_id"})
    if not _JUDGE_FRAME_RE.fullmatch(name):
        return "error", (404, {"error": "judge frame not found"})
    try:
        target = os.path.join(_run_dir(task_id), "judge_frames", name)
    except ValueError:
        return "error", (400, {"error": "invalid task_id"})
    if not os.path.isfile(target):
        return "error", (404, {"error": "judge frame not found"})
    content_type = ("text/plain; charset=utf-8" if name.endswith(".txt")
                    else "image/jpeg")
    # 判定帧/样本帧文件名含序号/时间戳且落盘后不可变：day 档缓存（重复
    # 拖回看/悬停换帧零重拉；2026-09-16 远程访问优化）。
    return "file", (target, content_type, False, None, False, "day")


# 留存语音的回看面（/recordings/<task_id>/audio/<file>）：只认「名字+常见
# 音频扩展名」的单段文件名（asr_<ms>.wav / takeover_reason_<ms>.ext 都过）。
_AUDIO_FILE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}\.(wav|webm|ogg|opus|mp3|m4a)$")
_AUDIO_CONTENT_TYPES = {
    "wav": "audio/wav",
    "webm": "audio/webm",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
}


def _recording_manifest(package_dir):
    """包 manifest；收尾窗口内把 worker 已落地的相机并进 videos。

    2026-09-12 回看提速：编码现在三路并行 + 每路分段，front 往往在开编几秒内
    就落地，而 manifest 要等整个收尾（native 索引 / 标准 bag / zip）才翻 ready。
    这两者之间原本是「页面什么都看不了」的空窗，现在 worker 每落一路写一次
    _finalize_progress.json，这里并进 manifest.videos —— 回看页既有的
    「manifest 带视频就整段重载」逻辑不用改一行，就能先接上能看的那几路。

    终态包（ready/error）不读进度文件：manifest 自己是权威，免得残留副本串味。
    """
    package_dir = package_dir or ""
    manifest = json_store.read_dict(os.path.join(package_dir, "manifest.json"))
    if not isinstance(manifest, dict):
        return manifest
    if str(manifest.get("status") or "") not in ("recording", "finalizing"):
        return manifest
    progress = json_store.read_dict(
        os.path.join(package_dir, _FINALIZE_PROGRESS_NAME))
    cameras = (progress or {}).get("cameras")
    if not isinstance(cameras, dict) or not cameras:
        return manifest
    videos = dict(manifest.get("videos") or {})
    ready = []
    for camera, meta in cameras.items():
        if camera in videos or not isinstance(meta, dict):
            continue
        videos[camera] = meta
        ready.append(camera)
    if not ready:
        return manifest
    merged = dict(manifest)
    merged["videos"] = videos
    # 诚实标记「这几路是先出来的」：页面想显示「其余编码中」有据可依。
    merged["videos_partial"] = sorted(ready)
    return merged


def _recording_asset(path):
    """Return (kind, value) for the small, allowlisted recording read surface."""
    parts = path.split("/")
    if len(parts) < 4 or parts[1] != "recordings":
        return None, None
    task_id = parts[2]
    if not _valid_task_id(task_id):
        return "error", (400, {"error": "invalid task_id"})
    package_dir = _recording_dir(task_id)
    if parts[3] == "watcher_input" and len(parts) == 5:
        name = parts[4]
        if not re.fullmatch(r"[a-f0-9]{64}\.jpg", name):
            return "error", (404, {"error": "watcher input not found"})
        for root in (os.path.join(_run_dir(task_id), "watcher_inputs"),
                     os.path.join(package_dir, "watcher_inputs")):
            target = os.path.join(root, name)
            if os.path.isfile(target):
                return "file", (target, "image/jpeg", False)
        return "error", (404, {"error": "watcher input not found"})
    if parts[3] == "timeline" and len(parts) == 4:
        return "json", _recording_timeline(task_id)
    if parts[3] == "manifest" and len(parts) == 4:
        manifest = _recording_manifest(_recording_dir(task_id))
        if manifest is None:
            return "error", (404, {"error": "recording package not found"})
        return "json", manifest
    if parts[3] == "native_episode" and len(parts) == 4:
        episode = json_store.read_dict(
            os.path.join(package_dir, "native_episode.json"))
        if episode is None:
            return "error", (404, {"error": "native episode not found"})
        return "json", episode
    if len(parts) == 5 and parts[3] == "standard_bag" and parts[4] in ("export", "download"):
        import bag_export_queue
        manifest = _load_manifest_or_404(package_dir)
        if manifest is None:
            return "error", (404, {"error": "recording package not found"})
        if manifest.get("recording_mode") == "log":
            return "error", (409, {"error": "log recording has no training bag"})
        if parts[4] == "export":
            payload = bag_export_queue.status(task_id, package_dir, manifest)
            if not bag_export_queue.deferred(manifest):
                payload["mode"] = "legacy"
            payload["recording_status"] = manifest.get("status")
            return "json", payload
        target = bag_export_queue.ready_file(package_dir, manifest)
        if target:
            return "file", (target, "application/x-tar", True)
        return "error", bag_export_queue.request(task_id, package_dir, manifest)
    if parts[3] in ("download", "download_full", "download_replay") and len(parts) == 4:
        # The legacy full-download routes retain their existing archive contract.
        replay = parts[3] == "download_replay"
        manifest = _recording_manifest(_recording_dir(task_id))
        if manifest is None:
            return "error", (404, {"error": "recording package not found"})
        import bag_export_queue
        if (not replay and bag_export_queue.deferred(manifest)
                and not bag_export_queue.ready_file(package_dir, manifest, include_legacy=True)):
            return "error", bag_export_queue.request(task_id, package_dir, manifest)
        try:
            target = _ensure_full_package_zip(package_dir, task_id, replay=replay)
        except ArchiveBusy as exc:
            return "error", (409, {"error": str(exc), "code": "archive_busy"})
        except Exception as exc:  # noqa: BLE001 - surface a useful HTTP error
            return "error", (500, {"error": f"full package build failed: {exc}"})
        return "file", (target, "application/zip", True,
                        _download_package_name(task_id, package_dir,
                                               suffix="-replay" if replay else ""))
    if parts[3] == "video" and len(parts) == 5 and parts[4] in {
        "front.mp4", "left.mp4", "right.mp4"
    }:
        target = os.path.join(package_dir, parts[4])
        return "file", (target, "video/mp4", False)
    if parts[3] == "audio" and len(parts) == 5:
        # 留存语音的回看口（ASR 录音 + 接管理由录音）：包内 audio/ 权威，
        # run 目录兜底（录制中/未打包 run 的回看同样可播）；接管旧档在 run
        # 根（未进 audio/）的平放量也兜底一手。文件名过白名单正则，单段无
        # 路径穿越面。
        name = parts[4]
        if not _AUDIO_FILE_RE.fullmatch(name):
            return "error", (404, {"error": "audio not found"})
        candidates = [os.path.join(package_dir, "audio", name)]
        try:
            run_dir = _run_dir(task_id)
            candidates.append(os.path.join(run_dir, "audio", name))
            if name.startswith("takeover_reason_"):
                candidates.append(os.path.join(run_dir, name))
        except ValueError:
            pass
        for target in candidates:
            if os.path.isfile(target):
                return "file", (target, _AUDIO_CONTENT_TYPES.get(
                    name.rsplit(".", 1)[-1], "application/octet-stream"), False)
        return "error", (404, {"error": "audio not found"})
    # F6 帧级回放面：包内样本 JPEG / sample.json（帧级步进不走 mp4 seek——
    # 存量 mp4 moov 尾置 + GOP∞，浏览器精确 seek 不可依赖）。目录名只认
    # sample-<ts>-<seq>（_copy_task_frames 拷进包的原名），文件只认三路
    # JPEG 与 sample.json——路径穿越（../）在分段校验下无路可走。
    if parts[3] == "frame" and len(parts) == 6:
        sample_name, file_name = parts[4], parts[5]
        if not _SAMPLE_DIR_RE.fullmatch(sample_name):
            return "error", (404, {"error": "sample frame not found"})
        if file_name == "sample.json":
            target = os.path.join(package_dir, "frames", sample_name,
                                  file_name)
            if not os.path.isfile(target):
                return "error", (404, {"error": "sample frame not found"})
            return "file", (target, "application/json", False)
        if file_name in _SAMPLE_FRAME_FILES:
            target = os.path.join(package_dir, "frames", sample_name,
                                  file_name)
            if not os.path.isfile(target):
                return "error", (404, {"error": "sample frame not found"})
            return "file", (target, "image/jpeg", False, None, False, "day")
        return "error", (404, {"error": "sample frame not found"})
    return "error", (404, {"error": "recording asset not found"})


# 帧级回放面的白名单（motion ReplayStore 的落盘形状）：
#   目录 sample-<unix_ms>-<6位序号>；文件 camera_{front,left,right}.jpg + sample.json。
_SAMPLE_DIR_RE = re.compile(r"^sample-(\d{1,19})-(\d{1,6})$")
_SAMPLE_FRAME_FILES = frozenset(
    f"camera_{cam}.jpg" for cam in ("front", "left", "right"))


# ── 厂商 bag 管理面（upload/check/list/delete 透传 motion gRPC）──────────────
# 三个端点全部以 run 的录制包 manifest 为锚：bag 名取自 manifest.vendor_record，
# 不会误操作别人的袋。只看得见 bag_process_mode=upload 队列里的包（平台默认）。
#
#   GET  /recordings/<task_id>/vendor_bag          完整性校验 + 厂商队列视图
#   POST /recordings/<task_id>/vendor_bag/upload   {"bag_names"?: [...],
#                                                   "action"?: 1..5}
#   POST /recordings/<task_id>/vendor_bag/delete   {"bag_names"?: [...]} —
#                                                   默认只删本 run 的 bag

def _manifest_bag_name(manifest):
    """manifest 里的厂商 bag 名（vendor_record 优先，vendor_stop/vendor_bag 兜底）。"""
    for block in ("vendor_bag", "vendor_record", "vendor_stop"):
        name = (manifest.get(block) or {}).get("bag_name") or ""
        if name:
            return name
    return ""


def _vendor_bag_payload(task_id, req):
    """GET/POST 公共前缀：校验 task_id + 读 manifest + 取 bag 名。

    返回 (task_id, bag_name, manifest, error_payload)；error_payload 非 None
    时调用侧直接应答。"""
    if not _valid_task_id(task_id):
        return None, "", None, (400, {"error": "invalid task_id"})
    manifest = json_store.read_dict(
        os.path.join(_recording_dir(task_id), "manifest.json"))
    if manifest is None:
        return None, "", None, (404, {"error": "recording package not found"})
    bag_name = _manifest_bag_name(manifest)
    return task_id, bag_name, manifest, None


def _vendor_bag_check_payload(task_id):
    _, bag_name, _, err = _vendor_bag_payload(task_id, None)
    if err is not None:
        return err
    if not bag_name:
        return 404, {"error": "该任务没有厂商 bag（未勾选录制或录制未成功）"}
    try:
        stub, timeout = _stub(20.0)
        check = stub.CheckRecordBag(
            CheckRecordBagRequest(bag_name=bag_name), timeout=timeout)
        listed = stub.ListRecordBags(
            ListRecordBagsRequest(start_index=0, max_nums=50), timeout=timeout)
        return 200, {
            "ok": True,
            "bag_name": bag_name,
            # 同 _check_vendor_bag 的厂商 quirk 处理：res 且无 error 才算在队列。
            "in_queue": bool(check.ok) and not check.error,
            "complete": bool(check.complete),
            "missing_topics": list(check.missing_topics),
            "check_error": check.error or "",
            # 厂商库存列表删除后留陈旧名字——原样透传但不可作存在性判据。
            "queue": list(listed.bags) if listed.ok else [],
        }
    except Exception as exc:  # noqa: BLE001 - motion 不可达也要诚实应答
        return 502, {"error": f"vendor bag check failed: {type(exc).__name__}: {exc}"}


def recording_vendor_bag_route(path):
    """/recordings/<task_id>/vendor_bag[/<op>] → (task_id, op) | (None, None).

    server 侧 do_GET 在进入 _recording_asset 前先经本函数识别厂商 bag 对账
    路由（只读；upload/delete 端点已随自研上传通道上线而移除，2026-09-16）。"""
    parts = path.split("/")
    if len(parts) == 4 and parts[1] == "recordings" and parts[3] == "vendor_bag":
        return parts[2], ""
    return None, None


# Standard bag（infra/rosbag-parse 契约自研导出 tar）的上传通道
# 由部署者配置 OSS/STS 或预签名 PUT 目标，见 standard_bag_upload.py。
#
#   POST /recordings/<task_id>/standard_bag/upload  {"bag_name"?: "..."} —
#       缺省上传本 run manifest.standard_bag 指向的 tar

def _standard_bag_name(manifest):
    """manifest 里的标准 bag 名（standard_bag.bag_name 优先，files 路径兜底）。"""
    name = (manifest.get("standard_bag") or {}).get("bag_name") or ""
    if name:
        return name
    rel = (manifest.get("files") or {}).get("standard_bag_tar") or ""
    base = os.path.basename(rel)
    return base[:-4] if base.endswith(".tar") else ""


def _load_manifest_or_404(package_dir):
    return json_store.read_dict(os.path.join(package_dir, "manifest.json"))


def _resolve_bag_name_with_repair(package_dir, task_id, manifest, req):
    """(bag_name, manifest, repair_report|None)。

    记账没有标准 bag 名时先走 standard_bag_repair 自愈（2026-09-20 起底：崩窗
    收尾的包 tar/样本其实都在，只差一步导出/记账）；修复成功则以盘上最新
    manifest 继续。调用方拿到空 bag_name 按原 404 口径应答，并把 report 透传
    给前端说明「为什么修不了」。"""
    if manifest.get("recording_mode") == "log":
        return "", manifest, None
    bag_name = ""
    if isinstance(req, dict):
        bag_name = str(req.get("bag_name") or "").strip()
    if bag_name:
        return bag_name, manifest, None
    bag_name = _standard_bag_name(manifest)
    if bag_name:
        return bag_name, manifest, None
    report = standard_bag_repair.repair_package(package_dir, task_id=task_id)
    if report.get("ok") and report.get("bag_name"):
        fresh = _load_manifest_or_404(package_dir)
        return report["bag_name"], (fresh if isinstance(fresh, dict) else manifest), report
    return "", manifest, report


def _standard_bag_upload_payload(task_id, req):
    if not _valid_task_id(task_id):
        return 400, {"error": "invalid task_id"}
    package_dir = _recording_dir(task_id)
    manifest = _load_manifest_or_404(package_dir)
    if manifest is None:
        return 404, {"error": "recording package not found"}
    import bag_export_queue
    if (bag_export_queue.deferred(manifest) and not (req or {}).get("bag_name")
            and not bag_export_queue.ready_file(package_dir, manifest)):
        return bag_export_queue.request(task_id, package_dir, manifest, upload=True)
    bag_name, manifest, repair = _resolve_bag_name_with_repair(
        package_dir, task_id, manifest, req)
    if not bag_name:
        return 404, {"error": "该任务没有标准 bag（未勾选录制或导出未成功）",
                     "repair": repair}
    if "/" in bag_name or ".." in bag_name:
        return 400, {"error": "invalid bag_name"}
    block = dict(manifest.get("standard_bag") or {})
    result = standard_bag_upload.upload_standard_bag(
        package_dir, bag_name, config=None,
        timeout_s=float((req or {}).get("timeout_s") or 300))
    block.update({
        "upload": {
            "ok": result["ok"],
            "transport": result["transport"],
            "remote": result["remote"],
            # 可直接访问的对象 URL（前端「复制地址」；oss/sts 通道才有）。
            "remote_url": result.get("remote_url") or "",
            "status": result["status"],
            "error": result["error"],
            "uploaded_at_unix_ms": result["timestamp_unix_ms"],
        },
    })
    # 上传结果回写 manifest：导出/上传两段各自可查（审计 JSONL 另存细节）。
    manifest["standard_bag"] = block
    try:
        json_store.write_json(
            os.path.join(package_dir, "manifest.json"), manifest)
    except OSError:
        pass
    code = 200 if result["ok"] else (
        501 if "未配置" in result["error"] else 502)
    return code, {
        "ok": result["ok"],
        "bag_name": result["bag_name"],
        "file": result["file"],
        "size_bytes": result["size_bytes"],
        "transport": result["transport"],
        "remote": result["remote"],
        "remote_url": result.get("remote_url") or "",
        "error": result["error"],
    }


def _standard_bag_enqueue_payload(task_id, req=None):
    """把本包的标准 bag 放进持久化上传队列（幂等；重试/续传由 worker 负责）。

    与 POST .../standard_bag/upload 的分工：upload 是「现在就传一次」的同步手
    动通道（返回真实结果），enqueue 是「交给队列、后台慢慢传」的异步通道——
    厂商的 file_manager 就是后者（四队列 + 重试 + 断点续传）。"""
    if not _valid_task_id(task_id):
        return 400, {"error": "invalid task_id"}
    package_dir = _recording_dir(task_id)
    manifest = json_store.read_dict(os.path.join(package_dir, "manifest.json"))
    if manifest is None:
        return 404, {"error": "recording package not found"}
    import bag_export_queue
    if bag_export_queue.deferred(manifest) and not (req or {}).get("bag_name"):
        return bag_export_queue.request(task_id, package_dir, manifest, upload=True,
                                        force=bool((req or {}).get("force")))
    bag_name, manifest, repair = _resolve_bag_name_with_repair(
        package_dir, task_id, manifest, req)
    if not bag_name:
        return 404, {"error": "该任务没有标准 bag（未勾选录制或导出未成功）",
                     "repair": repair}
    if "/" in bag_name or ".." in bag_name:
        return 400, {"error": "invalid bag_name"}
    try:
        import upload_queue as _upload_queue
        queue = _upload_queue.default_queue()
    except Exception as exc:  # noqa: BLE001 - 队列不可用如实报错，不静默
        return 501, {"ok": False,
                     "error": "upload queue unavailable: %s: %s"
                              % (type(exc).__name__, exc)}
    # force=True = 「重传」按钮语义：done 项清零重走全程（缺省幂等不动
    # done——自动入队路径零变化）。
    force = bool(isinstance(req, dict) and req.get("force"))
    item = queue.enqueue(package_dir, bag_name, task_id=task_id, force=force)
    status = queue.status() or {}
    return 200, {"ok": True, "item": item, "counts": status.get("counts"),
                 "force": force}


def _standard_bag_repair_payload(task_id, req=None):
    """POST .../standard_bag/repair {"enqueue"?: true} — 显式自愈 + 可选入队。

    与 upload/enqueue 内嵌的自动自愈同一修复函数：这个端点把「修没修成、修成
    什么样」直接摆在响应里（排障/UI 用）；enqueue=true 时修成的包顺便进上传
    队列（进程内队列，安全——外进程 CLI 严禁直写队列文件，见 repair 模块头）。"""
    if not _valid_task_id(task_id):
        return 400, {"error": "invalid task_id"}
    package_dir = _recording_dir(task_id)
    if _load_manifest_or_404(package_dir) is None:
        return 404, {"error": "recording package not found"}
    report = standard_bag_repair.repair_package(package_dir, task_id=task_id)
    payload = {"ok": report["ok"], "repair": report}
    if report["ok"] and report.get("bag_name")             and isinstance(req, dict) and req.get("enqueue"):
        try:
            import upload_queue as _upload_queue
            queue = _upload_queue.default_queue()
        except Exception as exc:  # noqa: BLE001 - 队列不可用如实报错
            payload["enqueue_error"] = "upload queue unavailable: %s: %s" % (
                type(exc).__name__, exc)
            return 200, payload
        payload["item"] = queue.enqueue(
            package_dir, report["bag_name"], task_id=task_id,
            force=bool(req.get("force")))
        payload["counts"] = (queue.status() or {}).get("counts")
    # already-ok 的 skip 视为修好了（幂等）；其余 skip = 无事可修如实 200，由
    # repair.detail 说明——只有 bag 在盘才给 ok。
    return 200, payload


def recording_standard_bag_route(path):
    """/recordings/<task_id>/standard_bag[/upload] → (task_id, op)|(None,None).

    op ∈ {"upload", "enqueue", "repair"}；GET 包文件本身仍走 _recording_asset
    的 files 通道。"""
    parts = path.split("/")
    if (len(parts) == 5 and parts[1] == "recordings"
            and parts[3] == "standard_bag"
            and parts[4] in ("upload", "enqueue", "repair", "export")):
        return parts[2], parts[4]
    return None, None


def request_standard_bag_export(task_id):
    import bag_export_queue
    if not _valid_task_id(task_id):
        return 400, {"ok": False, "error": "invalid task_id"}
    package = _recording_dir(task_id)
    manifest = _load_manifest_or_404(package)
    if manifest is None:
        return 404, {"ok": False, "error": "recording package not found"}
    return bag_export_queue.request(task_id, package, manifest)


# defer 档按需补编（CEREBELLUM_RECORD_VIDEO_MODE=defer）：收尾不转码，回看页要
# MP4 时再编——复用同一条收尾队列（串行闸/让路门/信号量全都不绕过），所以补编
# 不会重新制造 2026-09-15 那种并排开编风暴。
#
#   POST /recordings/<task_id>/video/encode        — 幂等触发（后台线程）
#   GET  /recordings/<task_id>/manifest            — 拉 manifest 时自动顺带触发
_VIDEO_ENCODE_LOCK = threading.Lock()
_VIDEO_ENCODE_INFLIGHT: set = set()


def video_encode_pending(manifest) -> bool:
    """本包是否处于「defer 档：还没编 MP4」状态。"""
    if not isinstance(manifest, dict) or not manifest.get("record_video"):
        return False
    video = manifest.get("video")
    if not isinstance(video, dict):
        return False
    if str(video.get("mode") or "") != "defer":
        return False
    return not bool(video.get("encoded"))


def video_encode_retryable(manifest) -> bool:
    """本包是否「编码失败、但素材还在盘上、可再编一次」。

    现场来源：镜像没带 opencv 时 eager 编码只会产出
    ``videos = {"error": "OpenCV unavailable: ..."}``，包仍是 ready、样本与
    JPEG 都在（``_strip_encoded_camera_jpegs`` 只在某路编码成功后才删源图）。
    补上 cv2 之后再编一次就能出片——前提是**源 JPEG 还在**：已经编成功的那
    几路源图已删，再编只会得到「某几路没帧」的残缺结果，所以这类包不参与
    重编（否则会把一份完整包换成残缺包）。"""
    if not isinstance(manifest, dict) or not manifest.get("record_video"):
        return False
    if video_encode_pending(manifest):
        return False
    videos = manifest.get("videos")
    if not isinstance(videos, dict) or not videos:
        return False
    if not str(videos.get("error") or ""):
        return False
    # 已出片的相机路数>0：部分成功，不重编。
    if [k for k, v in videos.items() if k != "error"]:
        return False
    # eager 失败时 encoded 本来就已经是 True（那只是「编过」）——这里按
    # mode 判：defer 档归 pending 那条路，eager 失败才是 retry。
    return str((manifest.get("video") or {}).get("mode") or "") != "defer"


def _package_frame_dirs(package_dir):
    """包内 frames/ 下的样本目录名（sample-<ms>-<seq>）。"""
    frames_dir = os.path.join(package_dir, "frames")
    try:
        names = os.listdir(frames_dir)
    except OSError:
        return []
    return sorted(n for n in names
                  if n.startswith("sample-") and n.count("-") >= 2)


def _video_encode_mode(manifest) -> str:
    """补编走哪种口径：defer（从未编过）/ retry（编过但失败）。"""
    return "retry" if video_encode_retryable(manifest) else "defer"


def video_encode_status(task_id):
    """只读补编状态（不触发）：供面板/排障。"""
    if not _valid_task_id(task_id):
        return {"ok": False, "state": "invalid", "detail": "invalid task_id"}
    package_dir = _recording_dir(task_id)
    manifest = json_store.read_dict(os.path.join(package_dir, "manifest.json"))
    if manifest is None:
        return {"ok": False, "state": "missing", "detail": "manifest 不存在"}
    with _VIDEO_ENCODE_LOCK:
        inflight = task_id in _VIDEO_ENCODE_INFLIGHT
    retryable = video_encode_retryable(manifest)
    if inflight:
        state = "encoding"
    elif video_encode_pending(manifest):
        state = "pending"
    elif retryable:
        state = "failed"
    elif isinstance(manifest.get("videos"), dict) and manifest["videos"]:
        state = "ready"
    else:
        state = "idle"
    return {"ok": True, "state": state,
            "mode": str((manifest.get("video") or {}).get("mode") or ""),
            "retryable": retryable,
            "videos": sorted((manifest.get("videos") or {}).keys()),
            "detail": (str((manifest.get("videos") or {}).get("error") or "")
                       if retryable else "")}


def encode_pending_video(task_id, *, idle_probe=None):
    """同步执行一次按需补编；返回 {"ok","state","detail","videos"}，不抛。

    两种待编状态共用这一条：defer 档（从未编过）与 retry（编过但失败，见
    ``video_encode_retryable``）。两者都不重导标准 bag、都不事后改剪集口径。"""
    if not _valid_task_id(task_id):
        return {"ok": False, "state": "invalid", "detail": "invalid task_id"}
    package_dir = _recording_dir(task_id)
    manifest_path = os.path.join(package_dir, "manifest.json")
    manifest = json_store.read_dict(manifest_path)
    if manifest is None:
        return {"ok": False, "state": "missing", "detail": "manifest 不存在"}
    retry_mode = video_encode_retryable(manifest)
    if not retry_mode and not video_encode_pending(manifest):
        videos = manifest.get("videos") if isinstance(manifest.get("videos"), dict) else {}
        if videos:
            return {"ok": True, "state": "already", "detail": "MP4 已就绪",
                    "videos": videos}
        return {"ok": False, "state": "not_pending",
                "detail": "本包不是 defer 待编（或没有勾选录制）"}
    state = json_store.read_dict(os.path.join(package_dir, "state.json")) or {}
    samples = state.get("samples") or []
    if not samples:
        # retry 路径的兜底：state.json 丢了 samples（旧版包在写 state 前被
        # 掐断），但 frames/ 目录还在——按目录重建条目，编码只认 path。
        frame_dirs = _package_frame_dirs(package_dir)
        if not frame_dirs:
            return {"ok": False, "state": "error", "detail": "state.json 无样本"}
        samples = [{"timestamp_unix_ms": int(m.group(1)) if (m := re.match(
                        r"sample-(\d+)-", name)) else 0,
                    "path": os.path.join("frames", name)}
                   for name in frame_dirs]
    ctx = {
        "task_id": task_id,
        "instruction": manifest.get("instruction", ""),
        "started_ms": manifest.get("started_at_unix_ms"),
        "record_video": True,
        "recording_mode": manifest.get("recording_mode"),
        "skip_encode": False,
        # 标准 bag 收尾时已经导出过：补编只补 MP4，不重导 tar（重导等于把
        # 几百 MB 的 bag 再写一遍）。
        "standard_bag_done": True,
        "defer_standard_bag": (manifest.get("bag_export") or {}).get("mode") == "on_demand",
        # native 索引在 defer 时是拿空 videos 写的，这里要重建；但源 JPEG
        # 已被「像素单源化」删掉的包（eager 收尾编完就删）不重建——那会把
        # 一份照着已出片 MP4 写好的索引换成「没有帧」的空索引。
        "vendor_record": ({"record_backend": "native"}
                          if _package_frame_dirs(package_dir) else {}),
        # 录制空窗口剪集随 defer 记账一起冻结（manifest.video.skip 已定稿；
        # 尾/bag 未记时保持全录行为，不事后改口）。
        "record_skip_windows": (manifest.get("video") or {}).get("skip"),
    }
    ended_ms = manifest.get("ended_at_unix_ms")
    try:
        videos, _native_episode, error = _encode_videos_in_subprocess(
            package_dir, samples, ctx, ended_ms, idle_probe=idle_probe)
    except Exception as exc:  # noqa: BLE001 - 补编失败只记账，不击穿 HTTP
        return {"ok": False, "state": "failed",
                "detail": "%s: %s" % (type(exc).__name__, exc)}
    # 编码器逐路写下的进度文件只服务编码窗口内的回看页；正常收尾在定稿时
    # 删它（_finalize_package），补编这条路同样要删——不删它会跟着进重建的
    # 下载 zip（run-d04a183fa0c3 实测漏进去了）。
    _remove_quiet(os.path.join(package_dir, _FINALIZE_PROGRESS_NAME))
    if not isinstance(videos, dict) or not videos:
        return {"ok": False, "state": "failed",
                "detail": error or "编码未产出 MP4"}
    if str(videos.get("error") or ""):
        # 只拿到 error 不算补编成功：manifest 保持失败态（下次再补），
        # 但把新的失败原因如实写回去——换环境重试的人要看得见是还是缺 cv2。
        _apply_video_encode_failure(manifest_path, manifest, videos)
        return {"ok": False, "state": "failed", "detail": str(videos["error"]),
                "videos": videos}
    manifest["videos"] = videos
    video = dict(manifest.get("video") or {})
    video.update({"mode": "retry" if retry_mode else "defer", "encoded": True,
                  "encoded_ms": int(time.time() * 1000),
                  # 补编实际剪帧后的对账（flags/windows/ranges 顺延）。
                  **_record_skip_manifest_block(ctx)})
    manifest["video"] = video
    # 失败时就地记下的那条（视频编码失败：…）随出片撤掉：不扯掉的话任务
    # 历史会同时说「✔ 3 路」和「编码失败」。
    old_error = str((manifest.get("_video_encode_error") or ""))
    if isinstance(manifest.get("errors"), list):
        # 老版内联 fallback 只把「视频编码失败：…」写进 errors，没写
        # _video_encode_error；所以按前缀再兜一层，避免出片后历史仍说编码失败。
        manifest["errors"] = [
            e for e in manifest["errors"]
            if e != old_error and not str(e).startswith("视频编码失败：")
        ]
    manifest.pop("_video_encode_error", None)
    manifest.pop("zip_excluded", None)
    files = manifest.get("files")
    manifest["files"] = {
        **(files if isinstance(files, dict) else {}),
        "download": os.path.basename(_full_package_zip_path(package_dir, task_id)),
    }
    # 包总字节重算（任务历史「包大小」列直读此键）：首收尾失败留下的值是
    # 「JPEG 全保留」时代的体量（run-d04a183fa0c3 实测 1.6GB；补编出片 +
    # 像素单源化后只剩 9MB），不刷新的话任务历史会一直挂着吓人的旧数。
    try:
        manifest["package_bytes"] = sum(
            os.lstat(os.path.join(root, name)).st_size
            for root, _dirs, files in os.walk(package_dir)
            for name in files)
    except OSError:
        pass
    # 一次更新清单，下一次下载时按需更新缓存 ZIP。
    try:
        json_store.write_json(manifest_path, manifest)
    except OSError as exc:
        return {"ok": False, "state": "error",
                "detail": "manifest 回写失败: %s: %s" % (type(exc).__name__, exc)}
    return {"ok": True, "state": "encoded",
            "detail": "MP4 已补编" if retry_mode else "MP4 已生成",
            "videos": videos}


def _apply_video_encode_failure(manifest_path, manifest, videos):
    """补编仍然失败：把原因写回 manifest，包保持可再试。"""
    message = "视频编码失败：%s" % videos.get("error")
    errors = manifest.get("errors") if isinstance(manifest.get("errors"), list) else []
    previous = str(manifest.get("_video_encode_error") or "")
    errors = [e for e in errors if e != previous]
    if message not in errors:
        errors.append(message)
    manifest["errors"] = errors
    manifest["_video_encode_error"] = message
    manifest["videos"] = videos
    try:
        json_store.write_json(manifest_path, manifest)
    except OSError:
        pass


def _finalize_rebuild_ctx(package_dir):
    """从包内文件重建 _finalize_package 需要的 ctx（队列 worker 的重启恢复）。

    三层来源（与 collect 的落盘一一对应）：
    - manifest.json：描述字段（instruction/task/detail/cycles/started_ms）、
      record_video、溯源对（card_id/operator_id/grounding_id）；
    - state.json：samples、vendor/replay/freeze 块、native 标记；
    - _finalize_tail.json：loop_rc/ended_ms/stop_errors/replay_superseded_by/
      auto_upload/card_snapshot。

    **frames/ 兜底**：旧版包在「拷帧完成、state.json 未写」窗口被进程重启掐断
    （拆分前 state.json 在编码后才写）——state.json 缺 samples 而 frames/ 下有
    sample-<ts>-<seq> 目录时，按目录重建 samples 条目（_sample_frame_meta 尽力
    补绑定材料）。返回 None = 包不可恢复（manifest 缺失）。"""
    package_dir = str(package_dir)
    manifest = json_store.read_dict(
        os.path.join(package_dir, "manifest.json"))
    if not isinstance(manifest, dict) or not manifest:
        return None
    state = json_store.read_dict(os.path.join(package_dir, "state.json"))
    state = state if isinstance(state, dict) else {}
    tail = json_store.read_dict(
        os.path.join(package_dir, _FINALIZE_TAIL_NAME))
    tail = tail if isinstance(tail, dict) else {}
    task_id = str(manifest.get("task_id")
                  or os.path.basename(package_dir) or "")
    samples = state.get("samples") or []
    if not samples:
        frames_dir = os.path.join(package_dir, "frames")
        rebuilt = []
        try:
            for name in sorted(os.listdir(frames_dir)):
                match = re.match(r"sample-(\d+)-\d+$", name)
                if not match:
                    continue
                target = os.path.join(frames_dir, name)
                if os.path.isdir(target):
                    rebuilt.append(
                        _sample_frame_meta(target, int(match.group(1))))
        except OSError:
            rebuilt = []
        if rebuilt:
            samples = rebuilt
    native_recording = (
        str(((state.get("vendor_record") or manifest.get("vendor_record"))
             or {}).get("record_backend") or "") == "native")
    record_video = bool(manifest.get("record_video"))
    ctx = {
        "task_id": task_id,
        "record_request_id": manifest.get("record_request_id")
        or tail.get("record_request_id") or "",
        "recording_generation": manifest.get("record_request_id")
        or tail.get("record_request_id") or "",
        "instruction": manifest.get("instruction", ""),
        "task": manifest.get("task", ""),
        "detail": manifest.get("detail", ""),
        "cycles": manifest.get("cycles", 0),
        "record_video": record_video,
        "recording_mode": manifest.get("recording_mode"),
        "brain_session_id": manifest.get("brain_session_id"),
        "capture_started_ms": manifest.get("capture_started_at_unix_ms"),
        "defer_standard_bag": (manifest.get("bag_export") or {}).get("mode") == "on_demand",
        "motion_addr": tail.get("motion_addr"),
        "frame_collection": state.get("frame_collection", {}),
        "record_vendor": bool(tail.get("record_vendor", manifest.get("record_vendor"))),
        "record_device": bool(tail.get("record_device")),
        "device_recording": state.get("device_recording") or tail.get("device_recording") or {},
        "platform_capture": bool(tail.get("platform_capture", record_video)),
        "platform_recording": state.get("platform_recording") or tail.get("platform_recording") or {},
        "platform_recording_error": state.get("platform_recording_error", ""),
        "recording_policy": state.get("recording_policy") or tail.get("recording_policy") or {},
        "capture_replay": bool(tail.get("capture_replay", True)),
        "auto_upload": bool(tail.get("auto_upload")),
        "card_id": manifest.get("card_id") or tail.get("card_id"),
        "card_snapshot": tail.get("card_snapshot")
        or manifest.get("card_snapshot"),
        "operator_id": manifest.get("operator_id") or tail.get("operator_id"),
        "grounding_id": manifest.get("grounding_id") or tail.get("grounding_id"),
        "package_dir": package_dir,
        "started_ms": manifest.get("started_at_unix_ms") or 0,
        "bag_name": f"cerebellum_{task_id}"[:160],
        "vendor_record": state.get("vendor_record")
        or manifest.get("vendor_record") or {},
        "vendor_stop": state.get("vendor_stop")
        or manifest.get("vendor_stop") or {},
        "replay_start": state.get("replay_start") or {},
        "replay_stop": (state.get("replay_stop") or {}),
        "replay_superseded_by": tail.get("replay_superseded_by"),
        "record_skip_windows": tail.get("record_skip_windows"),
        "replay_freeze": state.get("replay_freeze"),
        "freeze_ms": state.get("freeze_ms"),
        "samples": samples,
        "native_recording": native_recording,
        "native_package": native_recording and record_video,
        # collect 的产出一并回填（_finalize_package 从 ctx 读这些键）。
        "loop_rc": tail.get("loop_rc"),
        "ended_ms": int(tail.get("ended_ms") or 0),
        "stop_errors": list(tail.get("stop_errors") or []),
        "sample_root": "",
    }
    if not ctx["ended_ms"]:
        ctx["ended_ms"] = int(ctx["freeze_ms"] or manifest.get(
            "ended_at_unix_ms") or time.time() * 1000)
    return ctx


# 队列软重试判定：_encode_videos_in_subprocess 的两个「现在不该编」出错串
# （worker 槽忙 / flock 让位耗尽）——finalize_queue 据此走不耗 attempts 的
# 软重试。前缀匹配而非全等：错误文案可能带包名/次数等上下文。
_FINALIZE_DEFER_MARKERS = (
    "finalize worker busy",
    "finalize deferred after",
)


def _manifest_interrupted_by_restart(manifest) -> bool:
    """manifest 是否带「重启掐断收尾」的旧伤（9-15 前旧 sweep 一棍子翻的 error 牌）。

    判据 = errors 里有 sweep_interrupted_recordings 的 finalizing 分支老文案
    （"platform restarted during package finalization"）。队列化（2026-09-16）
    之前的版本在整机重启时把这类包直接标 error；材料其实都在盘上（实测
    run-1d51dd4ef1c1：4050 个 frames 样本目录、三路 mp4 已编出来）。把它当
    普通 error 终态幂等直过 = 这批包永远救不回来（force 入队也白排）。"""
    errors = (manifest or {}).get("errors")
    if not isinstance(errors, list):
        return False
    return any("platform restarted during package finalization" in str(e)
               for e in errors)


def finalize_one(task_id, *, takeover_summary=None, idle_probe=None):
    """Release only the generation observed by this terminal queue attempt."""
    before = (json_store.read_dict(os.path.join(_recording_dir(task_id), 'manifest.json'))
              if _valid_task_id(task_id) else {}) or {}
    token = before.get('record_request_id')
    result = _finalize_one(task_id, takeover_summary=takeover_summary,
                           idle_probe=idle_probe)
    if token and not result.get('deferred'):
        _recording_generation_finalize_end(task_id, token)
    return result


def _finalize_one(task_id, *, takeover_summary=None, idle_probe=None):
    """队列 worker 的单包收尾入口：重建 ctx → _finalize_package → 汇总结果。

    返回 {"ok", "deferred", "error", "manifest"}；绝不抛（队列循环纪律）。
    deferred=True = 收尾延后（worker 槽忙/让位耗尽），队列软重试不耗预算。
    包已终态（ready/error）= ok（幂等：done 项重开/重复 drain 直接过）；
    重启旧伤 error 例外，见函数体内注释。无样本可收（manifest 缺失）=
    ok=False——队列侧按硬失败退避。"""
    if not _valid_task_id(task_id):
        return {"ok": False, "deferred": False,
                "error": "invalid task_id", "manifest": None}
    package_dir = _recording_dir(task_id)
    ctx = _finalize_rebuild_ctx(package_dir)
    if ctx is None:
        return {"ok": False, "deferred": False,
                "error": "package manifest missing", "manifest": None}
    on_disk = json_store.read_dict(os.path.join(package_dir, "manifest.json")) or {}
    status = str(on_disk.get("status") or "")
    if status == "recording":
        # A queue record can outlive the package generation it was created for.
        # Never finalize a package that a newer same-task run is still writing.
        return {"ok": False, "deferred": True,
                "error": "package is still recording; stale finalize request",
                "manifest": on_disk}
    if status in ("ready", "error") and not (
            str(on_disk.get("video") or {}).startswith("defer")):
        # 已终态且非 defer 待编：幂等直过（force 重开由队列 enqueue 语义管，
        # 真正的重编走 video_encode_pending 的按需补编路径）。
        # 例外：重启掐断的旧伤 error（9-15 整机重启被旧 sweep 一棍子翻牌，
        # frames/state 材料都还在、rebuild 可完整重建）不直过——这正是队列
        # 重排要救的包；MP4 已在盘上的也会被 _finalize_package 重编并出
        # 终态记账（几分钟重编，对已坏几天的包是纯增益）。
        restart_wound = (status == "error"
                         and _manifest_interrupted_by_restart(on_disk))
        if not video_encode_pending(on_disk) and not restart_wound:
            return {"ok": True, "deferred": False, "error": "",
                    "manifest": on_disk}
        if restart_wound:
            # 翻回 finalizing：回看页立刻显示「收尾中」而不是死 error，
            # 且与 sweep 重排语义一致（队列完成才翻终态）。
            on_disk["status"] = "finalizing"
            try:
                _write_manifest(
                    os.path.join(package_dir, "manifest.json"), on_disk)
            except (OSError, ValueError):
                pass
    summary = takeover_summary or (lambda task: {})
    try:
        manifest = _finalize_package(ctx, summary, idle_probe=idle_probe)
    except Exception as exc:  # noqa: BLE001 - 单包故障绝不击穿队列
        return {"ok": False, "deferred": False,
                "error": "%s: %s" % (type(exc).__name__, exc),
                "manifest": None}
    errors = list(manifest.get("errors") or [])
    error = errors[0] if errors else ""
    deferred = any(marker in str(error) for marker in _FINALIZE_DEFER_MARKERS)
    if deferred:
        return {"ok": False, "deferred": True, "error": error,
                "manifest": manifest}
    # errors 非空 → 包标 error，但对队列而言这是「收尾有结论」：ok=True 不重试。
    # （error 包的重新收尾 = 显式 force 入队；编码失败这种没有重试意义。）
    return {"ok": True, "deferred": False, "error": "", "manifest": manifest}


def request_video_encode(task_id, *, idle_probe=None):
    """幂等触发按需补编（后台线程，不阻塞调用方）。"""
    status = video_encode_status(task_id)
    if not status.get("ok"):
        return status
    # pending = defer 档从未编过；failed = eager 编码失败但源帧还在（retryable）。
    # 两种都应当真正启动一次补编；encoding/ready/idle 才直接回现状。
    if status["state"] not in ("pending", "failed"):
        return status
    with _VIDEO_ENCODE_LOCK:
        if task_id in _VIDEO_ENCODE_INFLIGHT:
            return {"ok": True, "state": "encoding", "detail": "补编进行中"}
        _VIDEO_ENCODE_INFLIGHT.add(task_id)
    def _run():
        try:
            encode_pending_video(task_id, idle_probe=idle_probe)
        finally:
            with _VIDEO_ENCODE_LOCK:
                _VIDEO_ENCODE_INFLIGHT.discard(task_id)

    threading.Thread(target=_run, name="video-encode-%s" % task_id,
                     daemon=True).start()
    return {"ok": True, "state": "started", "detail": "已入队补编"}


def recording_video_encode_route(path):
    """/recordings/<task_id>/video/encode → (task_id, "encode") | (None, None)."""
    parts = str(path).split("/")
    if (len(parts) == 5 and parts[1] == "recordings"
            and parts[3] == "video" and parts[4] == "encode"):
        return parts[2], "encode"
    return None, None




def _read_jsonl_events(*paths):
    """依次尝试候选路径读 JSONL，返回解析好的 dict 列表；全部不存在 → None。

    run 目录是权威、录制包内拷贝是兜底（归档失败/单独回迁包时只剩拷贝）。None
    与 [] 有别：模型段 detail 对「无 vla.log」（描述性兜底）与「vla.log 空」同
    走兜底，但保留区分度让调用侧可判。"""
    for path in paths:
        try:
            handle = open(path, encoding="utf-8")
        except OSError:
            continue
        with handle:
            return replay_timeline.parse_jsonl(handle)
    return None


def _recording_timeline(task_id):
    """回放时间线（v2 三轨道：Instruction 切分 / Action 模型-人工分块+接管分支
    / Watcher 详情）。本函数只做 IO，组装规则全在 replay_timeline（纯构建器）。"""
    # run 目录（权威）：run 元数据 + 判定/接管/运动三路 stdout 日志。
    meta = json_store.read_dict(_run_file(task_id, "run.json")) or {}
    package_dir = _recording_dir(task_id)
    watcher_events = _read_jsonl_events(
        _run_file(task_id, "watcher.log"),
        os.path.join(package_dir, "watcher.log"))
    takeover_events = _read_jsonl_events(
        _run_file(task_id, "takeover.jsonl"),
        os.path.join(package_dir, "takeover.jsonl"))
    # F5.1/F5.3: 接管点级轨迹 + 语音链路台账（run 目录权威，包内回退）。
    takeover_trajectory = _read_jsonl_events(
        _run_file(task_id, "takeover_trajectory.jsonl"),
        os.path.join(package_dir, "takeover_trajectory.jsonl"))
    asr_markers = _read_jsonl_events(
        _run_file(task_id, "asr_markers.jsonl"),
        os.path.join(package_dir, "asr_markers.jsonl"))
    asr_used = _read_jsonl_events(
        _run_file(task_id, "asr_used.jsonl"),
        os.path.join(package_dir, "asr_used.jsonl"))
    vla_events = _read_jsonl_events(
        _run_file(task_id, "vla.log"),
        os.path.join(package_dir, "vla.log"))
    # Historical packages may contain a command trajectory.jsonl (older format;
    # 指令级轨迹，freeze 时随包归档；run 目录无此档，包内拷贝是唯一权威）。
    command_trajectory = _read_jsonl_events(
        os.path.join(package_dir, "trajectory.jsonl"))
    # Decoupled System0 adapters own motion execution and therefore may not
    # expose the legacy in-process command log. Their recording export carries
    # synchronized measured state instead; use it as the portable fallback.
    measured_trajectory = _read_jsonl_events(
        os.path.join(package_dir, "measured_trajectory.jsonl"))
    # F11 被抢占 cycle 实测窗口修复的打点源：robot_rpc.jsonl 的
    # vla_action_chunk_preempted 事件带真墙钟（vla.log cycle 行无 ts，
    # elapsed_s 估算与真实时刻差 1.5s+）。旧包无档 → 空列表，抢占拍窗口
    # 退推算（与修正前行为一致，一等退路）。
    robot_rpc_events = _read_jsonl_events(
        _run_file(task_id, "robot_rpc.jsonl"),
        os.path.join(package_dir, "robot_rpc.jsonl"))
    # 录制包（补充）：mail 切片（指令边界/台账兜底）+ 视频/样本锚点。
    mail_events = _read_jsonl_events(os.path.join(package_dir, "mail.jsonl"))
    # F12 Mails 轨道：run 自留信箱（Monitor 抄送自己的落件）——run 目录为准，
    # 包内副本兜底（旧包无此档 → 空列表，轨道退成只剩 outbox 主发事实）。
    self_inbox_events = _read_jsonl_events(
        _run_file(task_id, "monitor_inbox.jsonl"),
        os.path.join(package_dir, "monitor_inbox.jsonl"))
    # 输入类事件（events.jsonl）：人工判定多步 run 的指令边界唯一真值（see
    # replay_timeline._human_judge_step_ends）。run 目录为准，包内副本兜底。
    input_events = _read_jsonl_events(
        _run_file(task_id, "events.jsonl"),
        os.path.join(package_dir, "events.jsonl"))
    # Plan 热编辑审计（revision/operation/source）：run 目录权威，包内副本兜底。
    # 旧包没有该档 → None；时间线仍可按 vla/watcher 证据构建，只是少了
    # operation/source 这一层分类材料。
    plan_updates = _read_jsonl_events(
        _run_file(task_id, "plan_updates.jsonl"),
        os.path.join(package_dir, "plan_updates.jsonl"))
    manifest = _recording_manifest(package_dir)
    state = json_store.read_dict(os.path.join(package_dir, "state.json"))
    timeline = replay_timeline.build_timeline(
        task_id, meta, watcher_events or [], takeover_events, vla_events,
        mail_events or [], manifest, state,
        takeover_trajectory=takeover_trajectory or [],
        asr_markers=asr_markers or [],
        asr_used=asr_used or [],
        judge_frame_seqs=_judge_frame_seqs(task_id),
        command_trajectory=command_trajectory,
        measured_trajectory=measured_trajectory,
        robot_rpc_events=robot_rpc_events or [],
        self_inbox_events=self_inbox_events or [],
        input_events=input_events or [],
        plan_updates=plan_updates)
    clock = recording_clock.replay_metadata(package_dir)
    if clock:
        timeline['recording_clock'] = clock
    exposure = json_store.read_dict(os.path.join(package_dir, 'native_exposure.json'))
    if exposure:
        timeline['native_exposure'] = exposure
        timeline['native_frame_samples'] = [dict(at_ms=s['timestamp_unix_ms'],
            elapsed_ms=s['simulation_elapsed_ms'], physics_step=s['simulation_clock']['physics_step'],
            applied_action=s.get('applied_action')) for s in (state or {}).get('samples', [])
            if s.get('simulation_clock') and not s.get('simulation_segment_excluded')]
    return timeline
