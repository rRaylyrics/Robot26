#!/usr/bin/env python3
"""Resident client runtime and main domain composition.

The brain's `robot_run_task` tool POSTs a task here; the service runs the single
`cerebellum_robot` motion loop plus the resident watcher. Two feedback guarantees:

1. STARTUP CONFIRMATION (asynchronous by default): /run completes robot preflight and
   durable run admission, then returns `started:null, startup_state:"starting"` without
   waiting for process/VLA initialization. The run snapshot later changes to ready/failed/
   unconfirmed when the child emits `cycle_validated` (or exits/times out). Set
   XR_RUN_FAST_ACCEPT=0 for the legacy bounded synchronous confirmation response.
2. TERMINAL RESULT (async mail, guaranteed): the watcher always runs (it is what stops
   the VLA on a terminal verdict), and posts a `task_result` reply to the brain's
   `/sessions/{id}/mail` inbox on every terminal condition when the caller supplied
   brain_url (mails are always spooled to the outbox regardless), writing a result-marker once the
   POST truly lands. If no marker appears (watcher crashed/killed before reporting), the
   cerebellum's own fallback mails a minimal task_result — so the brain always hears
   back, never waits forever. Exactly-once via the marker. In run_mode=vla there is no
   watcher at all: that same fallback IS the terminal signal, and it spools to the
   outbox even with no brain inbox configured, so a budget-exhausted end produces a
   task_result trigger like a complete/error verdict does.

Single-motion: one run at a time (the robot is single-motion). A /run while busy
is rejected with 409 so the brain does not stack tasks on a moving arm.

Runs in the cerebellum container (has /opt/xr/py_env + the four vendored layers).
  POST /run        {instruction | task[/detail], cycles?, recording?,
                    brain_url?, brain_id?, task_id?, run_mode?, watcher_type?,
                    watcher_backend?, memory?,
                    grounding_id?,
                    vlm_base_url?, vlm_model?, vlm_api_key?,
                    thinking?, thinking_judge?, judge_hz?,
                    enforce_stop?, memory_scope?}
                    brain_url/brain_id are caller-owned callback metadata; the platform
                    never supplies or persists a destination when they are omitted.
                    (run_mode = "joint" | "vla" | "watcher", default "joint":
                     joint   = VLA loop + watcher judge (the full cerebellum task);
                     vla     = ONLY the VLA loop — no watcher, no judging, the run ends on
                               the cycle budget / terminate and the terminal mail is the
                               cerebellum's mode-aware report (stopped_by=vla_only);
                     watcher = ONLY the watcher — no motion at all, the VLM judge observes
                               the live scene and mails its verdict; the run ends on a
                               confirmed terminal verdict or /terminate)
                    (execution_scheme = "model" | "manual", default "model" — WHO drives the
                     arm: model = the VLA loop as before; manual = 人工遥操 — requires
                     run_mode=watcher; the run STARTs the vendor teleoperation task in
                     sync (操作员经主臂/摇操器直接操作机械臂) and every exit path STOPs it;
                     the platform only observes / records / judges)
                    (watcher_type = "vlm" | "human", default "vlm" — WHO judges when the
                     run has a watcher: vlm = the watcher package (Link judge), resident VLM picture judge;
                     human = human_watcher.py, NO model at all — the judge is a person
                     clicking 完成/失败 on the console (POST /verdict); the click is
                     recorded as the verdict and stops the run, the task_result mail
                     reports stopped_by=human. Meaningless with run_mode=vla.)
                   (thinking is the master; the thinking_* lanes are tri-state overrides —
                    absent = inherit the watcher's own chain, see GET /config; judge_hz =
                    judge dispatch cadence in [0.1, 10] Hz, e.g. 0.5 = one judge per 2 s —
                    absent = the watcher's VLM_WATCHER_JUDGE_HZ chain, default 0.4 (one judge / 2.5 s);
                    enforce_stop = tri-state: whether a CONFIRMED watcher verdict really
                    stops the VLA early — absent = the watcher's VLM_WATCHER_ENFORCE_STOP
                    chain (default ON); false = judge-only run, the VLA burns its full
                    cycle budget and the watcher just keeps judging/reporting)
                   -> 202 {accepted, started, task_id} | 200 {ok:false, started:false, error}
                      | 503 {ok:false, error, hint} robot-state preflight (GetState) failed —
                      launch refused because the arm state stream is stale; nothing spawned
  POST /stop       {reason?} -> motion SafeStop (soft stop; safe no-op when idle)
  POST /pause      -> hold the active run at the next cycle boundary (judge/summary suspend)
  POST /resume     -> clear the pause hold (idempotent)
  POST /terminate  {reason?} -> cancel the active run: reason INTO the stop sentinel +
                   SafeStop; NOT a process kill — both loops unwind at their next boundary
                   and the watcher's task_result mail reports stopped_by=terminate
  GET  /plan[?task_id=...] | /tasks/<task_id>/plan
                  -> inspect the full run Plan (omitted task_id = active run)
  POST/PATCH/PUT /plan | /tasks/<task_id>/plan
                  {operation: update|switch|append|replace_pending|replace|remove,
                   instruction?, instructions?, step_id?, expected_revision?}
                  -> atomically hot-edit only the active task's active/pending steps;
                     completed steps and active corrections are immutable.  A single
                     instruction run is represented as a one-step Plan.  Every write
                     returns a monotonic revision and stale expected_revision is 409.
  POST /takeover   -> 模型 run 的接管切换（模型驱动 ⇄ 人工遥操，可逆）：接管哨兵
                   落下后运动环原地悬停交出机械臂（在飞拍立刻取消；进程/清单/cycle 不
                   变），run 线程拉起厂商遥操任务；再次 POST = 取消接管——STOP 遥操、
                   撤哨兵，悬停中的运动环无缝恢复模型驱动。run 本体全程继续（观测/判
                   定/录制照跑），以终止或判定终局收尾、自动 STOP 遥操。仅对活动
                   model run 有效；manual run / 空闲 → 409
  POST /takeover/hold -> 并行接管的「理由必填」二次确认：人工遥操进行中识别为空 /
                   未录理由想收窗时，把接管扣回 modal 门——STOP 厂商遥操（机械臂
                   立即原地悬停，接管哨兵不撤、运动环依旧交权悬停），phase 回到
                   requested + awaiting_reason；/takeover/reason 收到非空理由后
                   run 线程按既有链路重新拉起遥操交权。仅「模型 run + 并行接管
                   active + 接管理由必填开着」受理；其余 409。
  POST /verdict    {verdict: "complete"|"error", note?} -> the HUMAN judge's call on the
                   active run (watcher_type=human only, else 409): the verdict file drops,
                   the human watcher records it; whether the click STOPS the run is the
                   run's unified 停机权 (enforce_stop) — enforced: the sentinel is touched
                   and the run unwinds; shadow: the verdict is logged/mailed but the run
                   continues on budget/terminate. First verdict wins, repeats answer
                   already=true
  GET  /healthz    -> {ok, busy, paused, active_instruction?}
  GET  /status     -> {busy, paused, active_instruction?, started_at?}
  GET  /state      -> snapshot + motion GetState
  GET  /obs        -> 3 cameras as base64 JPEG
  POST /groundings/capture -> freeze and persist the exact 3-camera JPEG set
  POST /groundings/<id>    -> validate point/bbox pixels against server-decoded image size
  POST /mail       long_memory_update envelope -> 接收大脑权威长期记忆邮件，
                     更新小脑只读副本。GET /memory/long?scope=... -> 副本当前版本
                     {scope, text, seq, updated_by, updated_at}（未写过 = text=""、
                     seq=0）。scope=L2/L3 长程任务 id，副本位于 <RUNS_ROOT>/long_memory/
                     <scope>.txt——小脑 judge/纠偏只读，不生成或覆盖；
                     /run memory_scope 显式指定（缺省 = 该 run 的 task_id），
                     run.json 记录 memory_scope。见 WATCHER_CONTRACT §分层模型。

Read-only observability. Every run persists its artifacts under
CEREBELLUM_RUNS_ROOT (default /data/cerebellum/cerebellum_runs, a mounted volume):
  <RUNS_ROOT>/<task_id>/run.json      run metadata (params, run_mode, times, rc, verdict)
  <RUNS_ROOT>/<task_id>/vla.log       the motion_loop stdout (VLA modes; JSONL phase lines)
  <RUNS_ROOT>/<task_id>/watcher.log   the watcher stdout (watcher modes)
  <RUNS_ROOT>/<task_id>/exit.json     {rc, exited_at} written at reap (the watcher folds it
                                       into its task_result mail as a `vla` block)
The mail outbox also spools under the mounted volume (CEREBELLUM_MAIL_OUTBOX, default
/data/cerebellum/cerebellum_mail.jsonl). Legacy /tmp/vla_{run,watch}_<id>.log files
from older server versions are still served (fallback) but nothing new lands there.
The stop/pause sentinels stay in /tmp — they are coordination files, not data.
Long-horizon grouping (二级关联): a /run may carry group_id[/group_name]; the run is then
recorded as a member of that long-horizon task. The group's own registry entry lives at
  <RUNS_ROOT>/_groups/<group_id>.json   {group_id, name, created_at, updated_at,
                                         closed_at, members:[task_id]}
  <RUNS_ROOT>/long_memory/<scope>.txt[.meta.json|.lock]   大脑权威长期记忆的小脑副本
Runs without a group field are 零散任务 (ungrouped). A group closes ONLY via an explicit
operator call — never on a timeout heuristic (a mid-flow break must not end the story).
  GET  /logs?task_id=<id>&stream=vla|watch&offset=<n>   per-task log tail (byte cursor)
  GET  /mail?offset=<n>                                 mail outbox tail (byte cursor)
  GET  /mails?task_id=<id>&scope=run|all                live 收发两箱（邮件节点列表，
                                                        形状与回放 F12 Mails 轨道同源：
                                                        out=outbox spool（本机发出），
                                                        in=节点信箱+run 自留信箱（本机收到）；
                                                        见 mail_view.py 模块头）
  GET  /tasks                                           recent tasks w/ log sizes + verdict
                                                       (no params: capped at 50 newest, `total`
                                                        reports the full on-disk count;
                                                        ?offset=&limit= row-level paging
                                                        {rows, total_rows, total_tasks} —
                                                        a group row counts as 1, never split)
  GET  /recordings/<task_id>/manifest                   saved task package metadata
  GET  /recordings/<task_id>/video/<front|left|right>.mp4  recorded camera video
  GET  /recordings/<task_id>/download                   complete task package (.zip)
  GET  /grounding/<task_id>                             latest SAM3 grounding box (run option)
  GET  /groups                                          long-horizon task groups (registry)
  POST /groups/<group_id>/close                         operator ends a long-horizon group
  POST /tasks/delete {task_ids:[...]}                   task-history GC: deletes the run dir,
                                                       replay package (videos included) and any
                                                       legacy /tmp logs per id; refuses the
                                                       currently running task; returns
                                                       {deleted, skipped:[{task_id, reason}]}
    GET  /config                                          resolved VLM defaults (api key redacted)

System 0 执行层（分层模型：本平台 = System 1，是唯一任务级意图写入者；System 0
是唯一实时执行器写入者——可插拔执行层 profile，注册表见 system0.py）:
  GET  /system0          -> {selected, selected_profile, options, updated_at}——当前对接
                            的 System 0（持久化选择 > CEREBELLUM_SYSTEM0 > 注册表默认）
  POST /system0          {system0} -> 声明/切换对接的 System 0（advisory：/run 不拦截，
                            每次 run 的 run.json 记录启动时刻的选择供溯源）
  POST /system0/selftest {system0?} -> 连通自检（只发 QUERY/只读 RPC，任意时刻安全）:
                            逐项 pass/warn/fail/skip + overall；校验当前部署机是否
                            满足所选 System 0（链路/从臂状态流/厂商控制通道/遥操通道/
                            观测链路）。planned（未接入）profile 返回明确的未接入结论。
  POST /master_follow    {enabled} -> 主从跟随（dual-arm-master-slave）：模型驱动运动
                            run 时主臂实时镜像从臂（厂商 SDK master_arm_mode=FOLLOW）。
                            持久化平台默认 + 立即向 motion 热切换（运动中拒绝 → 按
                            pending 存默认，下一次运动生效）；/run 也收 master_follow
                            tri-state（absent/null=平台默认），run.json 记录实值与
                            master_follow_applied。人工遥操方案不受影响。
  POST /home-judge/calibrate {clear?} -> 归位判断 home 球心标定（位姿球 v7）：
                            把「当前」双臂末端位置（end_pose xyz，米）存为 settings 仓
                            的 home 球心（扁平表恒 6 元）；clear=true 清除 → 回到按
                            关节编码器零位判定。动机：ReturnHome 归零到笛卡尔 home
                            位姿，IK 稳态解不唯一（joint4/joint5 可漂 ±9~12°），关节
                            空间判定糊不住散射；位姿球与归零目标同一空间——「两臂
                            末端落球心 ± 半径（默认 2cm）= 归位」，散射结构免疫，
                            只看位置不看朝向/夹爪（用户定调）。球心随 run 发车快照
                            下发（Link argv/人工支路），对已在场 run 不生效。
                            只读 GetState，不动机械臂。
  POST /vla/backends                  upsert one VLA backend (uri+数据协议 profile) into the
                                      vla_backends.json registry — the WebUI「自定义 VLA 接入」
                                      save button; runs still reference backends by id only
  POST /vla/backends/delete {id}      remove a backend (refused while a run uses it, or when
                                      it is the last one)
  POST /vla/test {uri, transport}     连通性探测：TCP + harrix-msgpack 握手（模型/horizon 元数据）
                                      + 推理探针（一拍合成观测，回包按服务端 server_timing
                                      拆成 server_infer_ms 推理 / network_ms 网络；
                                      probe_inference=false 退化为仅握手）
  GET/POST /settings                                    persistent PLATFORM defaults (no API key):
                                                       every /run — brain/接口 or 测试台 — inherits
                                                       these for fields it does not send; explicit
                                                       request values always win
  GET  /control-plane[/schema|/lock|/policy]           unified snapshot + protocol/lock/policy discovery
                                                       for CLI/MCP/Web callers
  POST /control-plane                                  {domain, operation, payload?, owner?,
                                                       lock_token?, actor?, confirm?}; routes settings,
                                                       Watcher, VLA(+note), System 0, XR-Harness,
                                                       cards, and safe run controls.  Leases are
                                                       process-scoped; persistent /policy can lock
                                                       model/Agent mutations; /stop remains an
                                                       emergency bypass and all other run writes
                                                       need confirm.
 GET  /*                                               static console (web/dist) when
                                                       CEREBELLUM_WEB_DIST is set; the console's
                                                       /cerebellum/* prefix is also accepted and
                                                       stripped so a same-origin build works here
All responses carry `Access-Control-Allow-Origin: *` (browser dev UI may be cross-origin).

Env: CEREBELLUM_PORT (default 5006 — serves HTTPS whenever CEREBELLUM_TLS_CERT/KEY
     exist, else plain HTTP), CEREBELLUM_MOTION_ADDR (default 127.0.0.1:50055),
     CEREBELLUM_WEB_DIST (serve the built web console from this dist directory),
     CEREBELLUM_GROUNDINGS_ROOT (default /data/cerebellum/groundings),
     No platform-level BRAIN_MAIL_URL/BRAIN_ID default is applied: the calling brain must
     attach its own callback target to each /run; when omitted, mail is spool-only.
     CEREBELLUM_STARTUP_TIMEOUT (default 12), CEREBELLUM_REAP_GRACE_S (default 20),
     CEREBELLUM_MAIL_OUTBOX (default /tmp/cerebellum_mail.jsonl — <= watcher default),
     VLM_WATCHER_* / CEREBELLUM_VLM_BASE_URL (VLM defaults for the watcher; per-run
     POST /run fields win — see GET /config).
"""
import base64
import copy
from contextlib import nullcontext
import fcntl
import glob
import http.cookiejar
import http.client
import io
import json
import math
import mimetypes
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from ._paths import configure_imports
configure_imports()
# main's domain modules resolve their host through this compatibility alias.
# Register before importing them: both entry points own exactly one runtime.
sys.modules['server'] = sys.modules[__name__]

import grpc  # noqa: E402
from PIL import Image  # noqa: E402
# 录制/回放的 Start/Stop Record/Replay 消息类型已随录制域平移 recordings.py
# （GetRecordStatusRequest 在平台侧本就无调用点，一并不再导入）。
from cerebellum_robot.motion_pb2 import (  # noqa: E402
    CalibrateGripperZeroRequest,
    GetObsRequest,
    GetStateRequest,
    HandEyeCalibrationCancelRequest,
    HandEyeCalibrationStartRequest,
    HandEyeCalibrationStatusRequest,
    HealthRequest,
    OperationResponse,
    ReturnHomeRequest,
    SafeStopRequest,
    ShutdownRequest,
)
from cerebellum_robot.rap_transport import RapTransport  # noqa: E402
# motion 服务的进程级常驻 gRPC 通道（按地址缓存 + 断线自动重连，见 motion_client
# 模块头的审计说明）：_stub() 与轨迹采样线程都走它，杜绝 channel-per-call 反模式。
import motion_client  # noqa: E402
import system0_devices
import control_stream
from control_stream import ControlStream
from state_events import CommandArbiter, StateEventHub, StateProjector
from data_sources import data_root as data_roots
from data_sources.data_root import data_path  # noqa: E402  数据根统一解析（缺省不再钉 /data）
from data_sources.settings_store import settings_revision
from data_sources.system0_registry import Registry as System0Registry, FLAGS as SYSTEM0_FLAGS
from system0_inputs import InputPool
from system0 import (  # noqa: E402
    DEFAULT_SYSTEM0_ID,
    install_adapter_profile as _install_adapter_profile,
    resolve_action_interpolation as _system0_action_interpolation,
    PROFILE_BY_ID as SYSTEM0_BY_ID,
    machine_snapshot as _system0_machine_snapshot,
    profiles_payload as _system0_profiles_payload,
    public_profile as _system0_public_profile,
    run_selftest as _system0_run_selftest,
)
from grounding import (  # noqa: E402
    GROUNDINGS_ROOT,
    GroundingError,
    STREAM_ORDER as GROUNDING_STREAM_ORDER,
    # 别名：/run 里 SAM3 的 grounding_prompt 是同部函数内的局部变量，直接同名会
    # 在函数域内遮蔽本导入并抛 UnboundLocalError。
    grounding_prompt as _grounding_prompt_text,
    validate_grounding_submission,
)
# grounding 工件根目录与只读取视图（目录/清单/就绪判定）已平移 grounding.py
# （Step 3/4 拆分）：server 侧历史下划线名经别名保住，捕获/保存端点零改动。
from grounding import (  # noqa: E402
    grounding_dir as _grounding_dir,
    grounding_manifest as _grounding_manifest,
    ready_grounding as _ready_grounding,
    valid_grounding_id as _valid_grounding_id,
)

PORT = int(os.environ.get("CEREBELLUM_PORT", "5006"))
CEREBELLUM_MOTION_ADDR = os.environ.get("CEREBELLUM_MOTION_ADDR", "127.0.0.1:50055")
# action_infer 单次推理的默认硬超时：与 motion_loop 的 --vla-timeout-s 同一条
# env 链（CEREBELLUM_VLA_TIMEOUT_S），但这里不读 compose 注入的 3s —— 单次 MCP
# 推理没有「下一拍」可重试，3s 会把冷启动的模型全部判超时。
ACTION_INFER_TIMEOUT_S = float(
    os.environ.get("CEREBELLUM_ACTION_INFER_TIMEOUT_S", "120") or 120)
CEREBELLUM_MANAENV_MOTION_ADDR = os.environ.get("CEREBELLUM_MANAENV_MOTION_ADDR", "127.0.0.1:50057")
CEREBELLUM_MEDIA_STREAM_BASE = os.environ.get("CEREBELLUM_MEDIA_STREAM_BASE", "").strip()
CEREBELLUM_MANAENV_MEDIA_STREAM_BASE = os.environ.get("CEREBELLUM_MANAENV_MEDIA_STREAM_BASE", "").strip()
# TLS（自签证书）：证书/key 存在时主端口直接切 HTTPS。浏览器只给安全上下文
# （https/localhost）开放麦克风——人工纠偏的 ASR 语音输入依赖它，用局域网 IP 直连
# 控制台时必须从 https://<ip>:<PORT> 打开。证书缺失 = 明文 HTTP（开发模式照常）。
TLS_CERT_PATH = (
    os.environ.get("CEREBELLUM_TLS_CERT", "").strip()
    or "/data/cerebellum/tls/cert.pem"
)
TLS_KEY_PATH = (
    os.environ.get("CEREBELLUM_TLS_KEY", "").strip()
    or "/data/cerebellum/tls/key.pem"
)


def _tls_available():
    return os.path.isfile(TLS_CERT_PATH) and os.path.isfile(TLS_KEY_PATH)
# Built web console (vite dist). When set, GETs that match no API route are served from
# this directory with an index.html fallback, and a `/cerebellum` API-prefix alias is
# accepted so the same-origin build's default base works here unchanged.  Some robot
# images bind the host's web-dist path through a separate Docker mount namespace; in
# that layout the configured mount can be present but empty from the platform process.
# Keep a persistent in-container fallback so a process-only reload cannot turn the
# console into a JSON 404 while the REST service remains healthy.
WEB_DIST = os.environ.get("CEREBELLUM_WEB_DIST", "").strip()
WEB_DIST_FALLBACKS = (
    "/data/cerebellum/web-dist",
    "/opt/xr-cerebellum/platform/web_dist",
    # 仓库内兜底（2026-10 端口归一）：直接运行 python cerebellum/platform/
    # server.py 时，<repo>/web/dist 就是构建产物的标准位——零 env 零 docker
    # 也出页（pnpm --dir web run build 即在此）。
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "web", "dist"),
)


def _web_dist_root():
    for candidate in (WEB_DIST, *WEB_DIST_FALLBACKS):
        if candidate and os.path.isfile(os.path.join(candidate, "index.html")):
            return os.path.realpath(candidate)
    return ""
# The python + platform dir used to launch motion/watcher subprocesses. In the
# container these are the baked paths; on a dev host they MUST be overridden to
# the host interpreter and the checked-out platform dir, otherwise every /run dies
# at subprocess.Popen with FileNotFoundError.
PY = os.environ.get("CEREBELLUM_PLATFORM_PYTHON", "/opt/xr/py_env/bin/python")
EXAMPLES = os.environ.get("CEREBELLUM_PLATFORM_DIR", "/opt/xr-cerebellum/platform")

# ─── VLA backend registry ────────────────────────────────────────────────────
# 注册表本体（加载/校验/upsert/delete/probe 与 mtime+size 键控缓存的写穿/失效）已
# 平移到同级 vla_registry.py（Step 2/4 拆分，行为与 wire 协议零变化）；server 这里只
# 保留 /vla/* 的 HTTP 分发与错误码映射（400 ValueError/TypeError、500 OSError 双档
# 不变）。历史下划线名以 import 别名保住，其余调用点零改动；路径常量与缓存/锁现以
# vla_registry 模块全局为准（隔离补丁请重绑 vla_registry.VLA_BACKENDS_PATH）。
from data_sources.vla_registry import (  # noqa: E402
    delete_vla_backend as _delete_vla_backend,
    probe_vla_endpoint as _probe_vla_endpoint,
    upsert_vla_backend as _upsert_vla_backend,
    vla_backends as _vla_backends,
)


# Run modes / 运动执行方案枚举（RUN_MODES / EXECUTION_SCHEMES / RUN_MODE_DEFAULT）
# 已平移到同级 settings_store.py（settings 保存侧校验与 /run 请求侧校验共用一份，
# 见下方 import；注释原文随迁）。


# Watcher judges: contract in docs/reference/WATCHER_CONTRACT.md; the single source of
# truth is watcher_registry.py (dependency-free, unit-testable). watcher_type ("who
# judges") and watcher_backend ("which process runs the vlm head") stay the legacy
# wire facets; watcher_scheme is the registry id. A new watcher form = one registry
# entry + one runner file.
from watcher_registry import (  # noqa: E402
    WATCHER_BACKEND_DEFAULT,
    WATCHER_BACKENDS,
    WATCHER_SCHEMES,
    WATCHER_TYPE_DEFAULT,
    resolve_watcher_judge,
    watcher_schemes_payload,
)
# Terminal-result mail (spool-always + POST-when-configured) — same channel of
# record the watcher heads use, so a cerebellum-issued task_result shows up in
# the same outbox the watcher mails land in.
from mail import Mailer, RetryQueue, post_envelope  # noqa: E402
# 收件持久 mailbox（mail node P0）：POST /mail 校验通过的件先落盘再分发，
# 本地模块名避开 stdlib mailbox；语义见 mail_store.py 模块头。
import data_sources.mail_store as mail_store
import mail_stream
import mail_subscribers  # noqa: E402
# 直播收发件箱（GET /mails）：outbox spool + 节点信箱 + run 自留信箱 → 收发两栏
# 的邮件节点（形状与回放 F12 Mails 轨道同源）。语义见 mail_view.py 模块头。
import mail_view  # noqa: E402
# 契约收尾共享实现（WATCHER_CONTRACT §1/§4）：兜底终局邮件的 envelope 骨架与
# 各判定头同源；env_flag/env_int 是原先散在 server/watcher 各文件里逐字重复的
# env 解析助手（server 侧历史名 _env_flag/_env_int_default 以别名接入）。
from watcher_contract import (  # noqa: E402
    build_task_result_envelope,
    env_flag as _env_flag,
    env_int as _env_int_default,
)
# Instruction-plan sequencer (指令清单 + 纠错注入): server 在 run 目录创建
# plan.json，判定进程（Link/人工）单写者推进子步、注入/清除纠偏，motion_loop
# 每 cycle 纯读热切换指令。契约见 docs/reference/WATCHER_CONTRACT.md §4.2。
import plan as instruction_plan  # noqa: E402
import runtime_overrides  # noqa: E402
import human_interaction  # noqa: E402  canonical human input/state rules
# 归位判断（home_judge）：纯逻辑与 run_request 校验共用（含缺省/取值域），
# 本模块只再引它的线程驱动壳——参数解析/归位状态机都在平台模块里可单测。
import home_judge  # noqa: E402
# 长期记忆桥的 flock+原子读写原语（memory_lane 与 REST 端点共用一份文件名约定；
# memory_lane 顶层仅 stdlib+mail 依赖，grpc 为惰性导入，server 引入它不拖重）。
from memory_lane import bridge_read as _long_bridge_read  # noqa: E402
from memory_lane import bridge_write as _long_bridge_write  # noqa: E402
# 文件级 JSON 持久化原语（原子写 tmp+os.replace / dict-or-None 尽力读）：
# server 侧全部 JSON 落盘点（run.json/manifest/哨兵/settings/system0/vla
# registry/vla_profile/exit.json）的读写底层收敛于此，业务 schema 校验仍留 server。
import data_sources.json_store as json_store  # noqa: E402
# FunASRNano typed-WebSocket bridge.  Import is lightweight; the third-party SDK
# itself is loaded lazily on the first ASR request so bare development imports
# and unit discovery do not require the deployment wheel.
import asr_bridge  # noqa: E402
# Unified control-plane contract (domain names, process-local configuration
# lease, and the request guard).  It deliberately imports no server symbols so
# CLI/MCP adapters can reuse the same wire vocabulary without importing this
# hardware-heavy module.
import control_plane  # noqa: E402
from control_mcp import rpc as _mcp_rpc  # noqa: E402
import perf_timeline  # noqa: E402
import run_events  # noqa: E402  统一系统事件流（GET/POST /events，见 run_events.py）
from observation_cache import ObservationStreamCache  # noqa: E402
from runtime_authority import (  # noqa: E402
    Authority as _RuntimeAuthority,
    EventKind as _RuntimeEventKind,
    RuntimeCoordinator as _RuntimeCoordinator,
)
# 平台持久默认（settings）域模块：加载/清洗/保存链 + RUN_MODES 等共用枚举 +
# saved_cadence_keys_to_drop（详见 settings_store.py 头注释）。历史下划线名以
# import 别名保住，server 内既有调用点零改动；模块状态 _settings 与锁
# SETTINGS_LOCK 现以 settings_store 模块全局为准。
from data_sources.settings_store import (  # noqa: E402
    EXECUTION_SCHEMES,
    RUN_MODES,
    RUN_MODE_DEFAULT,
    SETTINGS_KEYS,
    SETTINGS_LOCK,
    _post_settings,
    _settings,
    _settings_public_snapshot,
    _settings_snapshot,
    _write_settings,
    display_settings,
)
# /run 纯验证段（三态合并/字段校验/409 group_closed）已平移 run_request.py（Step 3/4
# 拆分，行为与 wire 协议零变化）：parse_run_request 返回冻结 RunSpec 或
# RequestError(status, body)。请求字段白名单（task_id/group_id/memory_scope）、
# tri-state 读取、接管回放速度解析、REMOVED_RUN_FIELDS、判定 VLM 默认与长程组
# 注册表只读取视图也随迁；server 经下列历史名别名继续使用（/logs /groups /
# /memory 端点、/config 报告与发射命令行）。
from run_request import (  # noqa: E402
    GROUPS_ROOT,
    RequestError,
    VLM_BASE_URL_DEFAULT,
    VLM_MODEL_DEFAULT,
    _TAKEOVER_REPLAY_SPEED_DEFAULT,
)
# 任务卡片域（批次二接线）：存储/校验/导入/LLM 标题生成全在 task_cards.py；
# param_registry 提供 /params 端点与卡片 groups 的元数据单一声明源。
import param_registry  # noqa: E402
import data_sources.task_cards as task_cards  # noqa: E402
from run_request import (  # noqa: E402
    _group_path,
    _load_group,
    _tri_bool,
    _valid_group_id,
    _valid_memory_scope,
    _valid_task_id,
    parse_run_request,
)
# 大脑权威长期记忆的小脑副本桥（Step 4/4 拆分，行为与 wire 协议零变化）：
# LONG_MEMORY_ROOT 常量与 _memory_long_paths/_memory_long_touch/
# _memory_long_snapshot/_memory_long_write/_memory_long_mail 已平移 long_memory.py。
# server 经下列历史名别名继续使用（/run 拉起 touch、发射命令行 --long-memory-dir、
# GET /memory/long 与 POST /mail 的 event=long_memory_update 分支）；单测隔离
# 落盘路径请重绑 long_memory.LONG_MEMORY_ROOT（server 侧不再持有该状态）。
from long_memory import (  # noqa: E402
    LONG_MEMORY_ROOT,
    _memory_long_mail,
    _memory_long_mail_apply,
    _memory_long_mail_validate,
    _memory_long_snapshot,
    _memory_long_touch,
    # 2026-10-27：旧 xr.memory.write 下线后，平台侧写入口
    # platform_write(memory.long) 走这里（同一 seq 递增语义）。
    _memory_long_write,
)
# 任务回放包域模块（Step 4/4 拆分，行为与 wire 协议零变化，端点与状态码不动）：
# 录制启停助手（_recording_start/_recording_finish/_recording_attach_grounding 及
# 帧拷贝/视频编码/归档内部件）、回放时间线（watcher.log 逐行解析）与只读取
# allowlist（_recording_asset/_judge_frame_asset）已平移 recordings.py；do_GET 的
# 四态资产分发（200 全量/206 单区间/416 越界/404）仍在本 handler。RECORDINGS_ROOT 为 /tasks 扫描
# 经别名共用；_recording_finish 追加了 takeover_summary 参数（依赖参数传入，
# 指向下方 _takeover_audit_summary——它属接管审计域，留在 server）。
import recordings  # noqa: E402
# 系统级性能监视（2026-09-14「用久了整机卡 / 主从跟随慢半拍」排障面板）：1Hz
# 采整机进程表+PSI+平台链路读数（观测缓存/接管/遥操/收尾沿），API /system/monitor/*，
# 时间轴上任意一点可见当时 top 进程与归因标签。
import sysmon  # noqa: E402
# 平台→motion RPC 的客户端侧打点（sysmon probe 注入的另一半；motion 服务端
# 拦截器账与它两相对照，差值即链路排队成本）。
import metrics_rpc  # noqa: E402
# 平台结构化日志（2026-09-15 生产站点 事故后）：按天落共享卷、每行带
# request_id/task_id；HTTP 层注入 X-Request-Id 与页面本地账（uiJournal）同源。
import logging  # noqa: E402
import logging_setup  # noqa: E402
from recordings import (  # noqa: E402
    RECORDINGS_ROOT,
    _judge_frame_asset,
    _recording_asset,
    _recording_attach_grounding,
    _recording_dir,
    _recording_enqueue_finish,
    _recording_finish,
    _recording_freeze,
    _recording_start,
    _recording_timeline,
    video_encode_retryable as _recording_video_retryable,
    _standard_bag_upload_payload,
    _standard_bag_enqueue_payload,
    _standard_bag_repair_payload,
    _vendor_bag_check_payload,
    recording_standard_bag_route,
    recording_vendor_bag_route,
    recording_video_encode_route,
    request_video_encode,
    video_encode_status,
)


def _watcher_schemes_payload():
    # Thin wrapper so handler tests can patch this name locally.
    return copy.deepcopy(watcher_schemes_payload())


def _video_encode_payload(task_id, req=None):
    """defer 档按需补编：POST /recordings/<task_id>/video/encode（幂等，后台线程）。

    传 req=None 时只回只读状态（GET 自动触发路径用这个形态）；
    GET /recordings/<task_id>/manifest 也会顺带触发（routes/get_dispatch_mixin），
    所以「回看页要 MP4 时才编」不需要前端改动。
    """
    if req is None:
        return 200, video_encode_status(task_id)
    try:
        result = request_video_encode(task_id, idle_probe=_launch_idle_s)
    except Exception as exc:  # noqa: BLE001 - 补编失败绝不击穿路由层
        return 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    code = 200 if result.get("ok") else 404
    return code, result


def _upload_queue_status_payload():
    """标准 bag 上传队列状态（持久化队列：pending/uploading/done/failed + 近项
    + 全局暂停位 + 各项续传账本有无）。"""
    try:
        import upload_queue as _upload_queue
        return 200, {"ok": True, **_upload_queue.default_queue().status()}
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False,
                     "error": "%s: %s" % (type(exc).__name__, exc)}


def _upload_queue_drain_payload(req=None):
    """触发一轮上传（后台线程，立即返回；真实结果看 status）。"""
    try:
        import upload_queue as _upload_queue
        queue = _upload_queue.default_queue()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False,
                     "error": "%s: %s" % (type(exc).__name__, exc)}
    threading.Thread(target=queue.drain_once, name="upload-drain",
                     daemon=True).start()
    return 202, {"ok": True, "detail": "已触发一轮上传", **queue.status()}


def _upload_queue_pause_payload():
    """全局暂停上传：drain 停止取新任务；在传项到分片边界停下并留续传账本。"""
    try:
        import upload_queue as _upload_queue
        queue = _upload_queue.default_queue()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    queue.pause()
    return 200, {"ok": True, "paused": True, "detail": "上传队列已暂停（在传项到分片边界停下，可续传）"}


def _upload_queue_resume_payload():
    """恢复上传队列：清暂停标记并立即催一轮 drain（带账本的项续传）。"""
    try:
        import upload_queue as _upload_queue
        queue = _upload_queue.default_queue()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    queue.resume()
    threading.Thread(target=queue.drain_once, name="upload-drain",
                     daemon=True).start()
    return 200, {"ok": True, "paused": False, "detail": "上传队列已恢复"}


def _upload_queue_cancel_payload(req=None):
    """取消当前在传项（可选 body {task_id}）：分片边界停下、账本保留、项回
    pending 等续传。无在传项返回 409。"""
    try:
        import upload_queue as _upload_queue
        queue = _upload_queue.default_queue()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    task_id = str(((req or {}).get("task_id") or "")).strip() or None
    if queue.cancel_active(task_id=task_id):
        return 202, {"ok": True, "detail": "已请求取消（分片边界停下，保留续传账本）"}
    return 409, {"ok": False, "error": "当前没有匹配的在传项"}


def _upload_queue_hold_payload(req=None):
    """扣住一条排队项；在传项于分片边界停止并保留续传账本。"""
    try:
        import upload_queue as _upload_queue
        queue = _upload_queue.default_queue()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    task_id = str(((req or {}).get("task_id") or "")).strip()
    if not task_id:
        return 400, {"ok": False, "error": "task_id 必填"}
    rec = queue.hold(task_id)
    if rec is None:
        return 404, {"ok": False, "error": "上传队列里没有该任务"}
    detail = ("已请求取消（在传项到分片边界停下，保留续传账本）"
              if rec.get("state") == "uploading"
              else "已取消排队（人工扣住，点续传继续）")
    return 202, {"ok": True, "item": rec, "detail": detail}


def _upload_queue_discard_payload(req=None):
    """彻底取消一条上传，并删除对应续传账本。"""
    try:
        import upload_queue as _upload_queue
        queue = _upload_queue.default_queue()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    task_id = str(((req or {}).get("task_id") or "")).strip()
    if not task_id:
        return 400, {"ok": False, "error": "task_id 必填"}
    rec = queue.discard(task_id)
    if rec is None:
        return 404, {"ok": False, "error": "上传队列里没有该任务"}
    detail = ("已请求取消上传（在传项到分片边界停下后从队列移除）"
              if rec.get("state") == "uploading"
              else "已从队列移除（不再上传；想再传点一键上传重来）")
    return 202, {"ok": True, "item": rec, "detail": detail}


def _finalize_queue_status_payload():
    """收尾队列状态（pending/finalizing/done/failed 计数 + 全部项 + 暂停位）。"""
    try:
        import finalize_queue
        return 200, {"ok": True, **finalize_queue.default_queue().status()}
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False,
                     "error": "%s: %s" % (type(exc).__name__, exc)}


def _finalize_queue_drain_payload(req=None):
    """触发一轮收尾（后台线程，立即返回；真实结果看 status）。"""
    try:
        import finalize_queue
        queue = finalize_queue.default_queue()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    task_id = str((req or {}).get("task_id") or "").strip() or None
    if task_id is not None and (not _valid_task_id(task_id) or queue.item(task_id) is None):
        return 404, {"ok": False, "error": "queued recording not found"}
    threading.Thread(target=queue.drain_once, kwargs={"task_id": task_id}, name="finalize-drain",
                     daemon=True).start()
    return 202, {"ok": True, "detail": "已触发一轮收尾", **queue.status()}


def _finalize_queue_pause_payload(req=None):
    """全局暂停收尾：drain 不再取新任务；在传的编码子进程跑到完成（分片写盘
    中途不可安全中断）。"""
    try:
        import finalize_queue
        queue = finalize_queue.default_queue()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    if req is not None and "task_ids" in req:
        tasks = req["task_ids"]
        held = req.get("held", True)
        if (not isinstance(tasks, list) or not tasks or len(tasks) > 128
                or not all(isinstance(task, str) and _valid_task_id(task) for task in tasks)
                or not isinstance(held, bool)):
            return 400, {"ok": False, "error": "invalid recording hold request"}
        try:
            queue.set_held(dict.fromkeys(tasks), held)
        except ValueError as exc:
            return 409, {"ok": False, "error": str(exc)}
        return 200, {"ok": True, "task_ids": tasks, "held": held}
    queue.pause()
    return 200, {"ok": True, "paused": True,
                 "detail": "收尾队列已暂停（在传项编码到完成；pending 项不再开始）"}


def _finalize_queue_resume_payload():
    """恢复收尾队列：清暂停标记并立即催一轮 drain。"""
    try:
        import finalize_queue
        queue = finalize_queue.default_queue()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    queue.resume()
    threading.Thread(target=queue.drain_once, name="finalize-drain",
                     daemon=True).start()
    return 200, {"ok": True, "paused": False, "detail": "收尾队列已恢复"}


def _finalize_queue_requeue_payload(req=None):
    """failed/done 项重新入队（body {task_id, force?}）。

    failed → attempts 清零回 pending（重试收尾）；done + force=True → 重开
    （「重新收尾」：包在 ready 后被人工改动时重走定稿）。task_id 缺省 = 把
    全部 failed 项重排。"""
    try:
        import finalize_queue
        queue = finalize_queue.default_queue()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    task_id = str(((req or {}).get("task_id") or "")).strip()
    force = bool((req or {}).get("force"))
    if task_id:
        package_dir = _recording_dir(task_id)
        if not os.path.isdir(package_dir):
            return 404, {"ok": False, "error": "包目录不存在"}
        rec = queue.enqueue(task_id, package_dir, force=force)
        return 200, {"ok": True, "item": rec, **queue.status()}
    # 无 task_id：批量重排全部 failed（不动 done——force 批量重开是显式决策）。
    requeued = []
    with queue._lock:
        candidates = [rec["task_id"] for rec in queue._records.values()
                      if rec["state"] == "failed"]
    for candidate in candidates:
        rec = queue.enqueue(candidate, force=False)
        if str(rec.get("state") or "") == "pending":
            requeued.append(candidate)
    return 200, {"ok": True, "requeued": requeued, **queue.status()}


def sweep_stale_running_runs():
    """At startup there are no live run threads owned by this platform.

    Every persisted running task is interrupted, including one started seconds
    ago. Preserve the legacy finished status and explicitly mark the recovery
    time so it cannot be confused with a measured device stop timestamp.
    """
    from data_sources.run_recovery import recover_runs
    return recover_runs(RUNS_ROOT, read=_read_run_json, patch=_run_meta_patch,
                        sentinel=_sentinel_file, reconcile=_runtime_for_task)


def _env_float_module(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return float(default)
    try:
        return float(raw)
    except ValueError:
        return float(default)


def _read_run_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


# Persistent, categorized per-task run artifacts (the platform is a shared test bench:
# losing /tmp + logs on container restart is not acceptable). The cerebellum data
# volume is already mounted, so the runs root rides it. Sentinels stay in /tmp
# (coordination, not data); recordings stay in their own task_packages store.
RUNS_ROOT = os.environ.get(
    "CEREBELLUM_RUNS_ROOT", data_path("cerebellum_runs")
)
PLAN_REVIEW_MAX_AGE_S = max(
    1.0,
    min(120.0, float(os.environ.get("CEREBELLUM_PLAN_REVIEW_MAX_AGE_S", "30"))),
)
# Data-collection card dispatches are durable, operator-facing envelopes.  They
# intentionally live outside card definitions and run artifacts so a card can
# be dispatched many times and a pending dispatch survives a service restart.
# 任务与卡片域已下沉 domains/tasks_cards.py（2026-09 拆分）：卡片派发状态机、任务列表与删除、
# 产物清单、判定头任务与卡片依赖安装。历史下划线名原样再导入——server 侧调用点与测试
# （server._task_entry / server._dispatch_start / server._apply_card_run_defaults 等）零改动。
from domains.tasks_cards import (  # noqa: E402
    CARD_DISPATCH_ROOT,
    CARD_DISPATCH_LOCK,
    _dispatch_path,
    _dispatch_read,
    _dispatch_write,
    _dispatch_public,
    _card_run_payload,
    _apply_card_run_defaults,
    _dispatch_start,
    _delete_tasks_payload,
    _collect_task_artifacts,
    _task_entry,
    _tasks_page_payload,
    _tasks_payload,
    _install_card_dependencies,
    _RANGE_SPEC_RE,
    _range_bounds,
)
# GROUNDINGS_ROOT（grounding 工件根目录常量）已随只读取视图平移 grounding.py。

# 哨兵（stop/pause/verdict/correction/hold/result）统一根目录：单元测试把它 patch
# 成临时目录，避免碰运行实例的真实 /tmp/vla_*。
_SENTINEL_TMP = "/tmp"


# 平台持久默认（cerebellum_settings.json）的加载/清洗/保存链（SETTINGS_PATH/
# SETTINGS_LOCK/SETTINGS_KEYS、RUN_MODES 等枚举、_load_settings/_settings/
# _settings_snapshot/_sanitize_settings/_write_settings/_post_settings、
# saved_cadence_keys_to_drop）已整体平移到同级 settings_store.py（Step 3/4 拆分，
# 行为与 wire 协议零变化）。历史名经下方 import 别名保住，端点代码零改动；
# 单测隔离落盘路径请重绑 settings_store.SETTINGS_PATH（server 侧不再持有）。

# ----------------------------------------------------------------------------
# System 0 执行层选择（分层模型见 system0.py 头注释）：本平台（System 1）对接的
# 实时执行层是可插拔 profile。选择持久化在数据卷（restart/rebuild 存活），
# 优先级：持久化文件 > CEREBELLUM_SYSTEM0 > 注册表默认。选择本身是「声明」——
# /run 不拦截（advisory），真实性由 POST /system0/selftest 的连通自检背书，
# 每个 run 的 run.json 记录当时的 System0 供溯源。
# ----------------------------------------------------------------------------
SYSTEM0_PATH = os.environ.get(
    "CEREBELLUM_SYSTEM0_PATH", data_path("system0.json")
)
SYSTEM0_LOCK = threading.RLock()
from domains.system0 import (
    _discover_system0,
    _start_adapter_discovery_retry,
    _load_system0,
    _system0_selected_id,
    _system0_execution_id,
    _system0_scene_options,
    _system0_selected_scene,
    _system0_capability,
    _system0_motion_addr,
    _system0_media_stream_base,
    _system0_camera_streams,
    _system0_mjpeg_url,
    _system0_home_duration_available,
    _home_duration_available,
    _native_home_rows,
    _system0_observation_key,
    _invalidate_system0_observations,
    _vla_supports_system0,
    _system0_vla_options,
    _system0_vla_compatibility,
    _system0_vla_backend,
    _vla_execution_timing,
    _system0_snapshot,
    _system0_machines_payload,
    _system0_runtime_status,
    _system0_save_payload,
    _system0_configure_payload,
    _system0_refresh_payload,
    _system0_probe_payload,
    _system0_input_read_payload,
    _system0_input_remove_payload,
    _system0_activate_payload,
    _system0_save_legacy_payload,
    _system0_deps,
    _system0_selftest_payload,
    _reset_simulation_before_run,
    _system0_reset_payload,
)
from domains.native_context import (  # noqa: E402
    _native_context_clear_payload,
    _native_context_default_machine_id,
    _native_context_get_payload,
    _native_context_select_payload,
)

_SYSTEM0_INPUT_LOCK = threading.RLock()

# ── unified extension registry / device provider view ─────────────────────
# The host parses CEREBELLUM_EXTENSION_PROFILE exactly once at boot, then
# injects that same registry into the VLA and System0 provider views *before*
# System0Registry captures its RAP rows.  A later refresh atomically replaces
# only the derived provider rows; the Registry object (persistent rows,
# in-memory devices, discovery errors, input leases) is never rebuilt.
_extension_registry = None
_extension_registry_lock = threading.Lock()
# Frozen device-provider registry from the one boot assembly.  Later telemetry/
# shadow refreshes copy these specs so inventory never claims a VLA/RAP
# selection that the live consumers are not actually using.
_device_provider_registry = None
EXTENSION_PROFILE_ENV = "CEREBELLUM_EXTENSION_PROFILE"
_EXTENSION_BOOT_ID = uuid.uuid4().hex


def _install_device_provider_registry(registry):
    """Bind one host-built registry at boot (never a runtime hot swap).

    Device-provider selection is frozen for the life of the process: VLA and
    System0 must keep consuming the same boot registry.  A later extension
    refresh only changes telemetry/shadow selection; it must not partially swap
    the live System0 provider view (SYSTEM0_BY_ID/InputPool would split).
    """
    if "SYSTEM0_REGISTRY" in globals():
        return
    try:
        from plugins import device_providers as providers
        providers.install_registry(registry)
    except Exception as exc:  # noqa: BLE001 - boot stays on the legacy path
        print(f"[device-providers] install failed: {type(exc).__name__}: {exc}",
              flush=True)


def _freeze_device_specs(registry):
    """Keep a refreshed inventory truthful to the boot-bound device consumers."""
    source = _device_provider_registry
    if source is None or source is registry:
        return
    for kind in ("vla", "rap"):
        if (not registry.is_blocked(kind)
                and registry.specs(kind) == source.specs(kind)):
            continue
        for spec in registry.specs(kind):
            registry.unregister(kind, spec.id)
        registry.clear_block(kind)
        for spec in source.specs(kind):
            registry.register(spec)
        registry.add_diagnostic(
            f"{kind}: device provider selection is startup-bound; "
            "boot selection retained (restart to change)")


def _extensions_registry(*, refresh: bool = False):
    """Unified registry singleton (read-only manifests; no plugin imports).

    Building a registry at boot is also the single device-provider assembly
    point: the same object is injected before the System0 Registry captures its
    RAP rows.  Later refreshes only change telemetry/shadow selection; they do
    not hot-swap VLA/System0 device views.  ``refresh=True`` is used at boot and
    before lazily constructing the shadow service so a changed
    CEREBELLUM_EXTENSION_PROFILE is not masked by a cache built for a previous
    test/boot.  GET inventory never starts anything.
    """
    global _extension_registry, _device_provider_registry
    with _extension_registry_lock:
        if _extension_registry is None or refresh:
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if root not in sys.path:
                sys.path.insert(0, root)
            from plugins.extensions import build_registry
            _extension_registry = build_registry()
            if "SYSTEM0_REGISTRY" not in globals():
                _device_provider_registry = _extension_registry
            _install_device_provider_registry(_extension_registry)
            _freeze_device_specs(_extension_registry)
            diagnostics = _extension_registry.inventory().get("diagnostics") or []
            if diagnostics:
                preview = "; ".join(str(item) for item in diagnostics[:3])
                print(f"[extensions] profile diagnostics ({len(diagnostics)}): "
                      f"{preview}", flush=True)
        return _extension_registry


def _compose_extension_profile():
    """Pick the one boot profile source before the registry is built.

    An externally set ``CEREBELLUM_EXTENSION_PROFILE`` always wins and stays
    read-only. Otherwise freeze the managed profile in this process so direct
    environment consumers and child workers keep the same boot configuration
    until the supervisor starts a new process.
    """
    path = os.path.abspath(data_path("extension_profile.json"))
    external = str(os.environ.get(EXTENSION_PROFILE_ENV) or "").strip()
    if external:
        authority = "env"
        injected = False
    elif os.path.isfile(path):
        from plugins.extensions import _load_unified_document, ExtensionError
        try:
            inline = json.dumps(_load_unified_document(path), separators=(",", ":"))
        except ExtensionError:
            # A broken managed file must fail closed. The management endpoint
            # still reads the original and exposes the specific repair details.
            inline = '{"schema":0}'
        os.environ[EXTENSION_PROFILE_ENV] = inline
        authority = "managed"
        injected = True
    else:
        authority = "legacy"
        injected = False
    return {
        "authority": authority,
        "managed_path": path,
        "injected": injected,
        "legacy_shadow_override": bool(
            str(os.environ.get("CEREBELLUM_SHADOW_WATCHER_PROFILE") or "").strip()
        ) and authority in ("managed", "env"),
    }


# Freeze the profile source exactly once, before System0Registry captures its
# provider view and before every direct env consumer resolves the same path.
_EXTENSION_PROFILE_BOOT = _compose_extension_profile()


# Boot the profile before the System0 Registry captures its RAP provider view.
# Failure is fail-closed: construction below still loads the persistent rows.
try:
    _extensions_registry(refresh=True)
except Exception as _exc:  # noqa: BLE001 - control plane must still import
    print(f"[extensions] boot registry failed: {type(_exc).__name__}: {_exc}",
          flush=True)


# Connection configuration is local; capabilities belong to the remote adapter.
# No configured registry keeps the explicit legacy deployment path intact.
_registry_path = os.environ.get("CEREBELLUM_SYSTEM0_REGISTRY", "")
if not _registry_path and os.path.isfile(data_path("system0-connections.json")):
    _registry_path = data_path("system0-connections.json")
_SYSTEM0_REGISTRY_EXPLICIT = bool(_registry_path)
SYSTEM0_REGISTRY = System0Registry(_registry_path)
# Only an explicit environment address can bootstrap an implicit registry.
SYSTEM0_LEGACY = os.environ.get("CEREBELLUM_SYSTEM0_LEGACY", "0") == "1"
_default_id = os.environ.get("CEREBELLUM_SYSTEM0", "").strip() or DEFAULT_SYSTEM0_ID
_configured_rap_address = os.environ.get("CEREBELLUM_MOTION_ADDR", "").strip()
if (_configured_rap_address and not _SYSTEM0_REGISTRY_EXPLICIT
        and not SYSTEM0_REGISTRY.connections and not SYSTEM0_LEGACY):
    SYSTEM0_REGISTRY.connections[_default_id] = {"id": _default_id, "motion_addr": _configured_rap_address}
_LEGACY_SYSTEM0_PROFILES = dict(SYSTEM0_BY_ID)




if SYSTEM0_REGISTRY.connections:
    # Read-only startup discovery. Failure cannot silently activate a legacy
    # hardware profile or preserve capabilities from a different deployment.
    SYSTEM0_BY_ID.clear()
    for _key, _connection in SYSTEM0_REGISTRY.connections.items():
        try:
            _discover_system0(_key)
        except ValueError as _exc:
            _placeholder = {"kind": "unavailable", "summary": "Adapter discovery unavailable", "actuators": [],
                            "max_action_interpolation": 0, "action_chunk_alignment": False}
            _placeholder.update(id=_key, label=_connection.get("label", _key),
                                descriptor_source="unavailable", discovery_error=str(_exc),
                                status="deployed", scenes=(), checks=(), scene_switch_mode="none")
            _placeholder.update({flag: False for flag in SYSTEM0_FLAGS})
            _install_adapter_profile(_placeholder)

    # An implicit default connection is the compatibility path used by
    # installations that have not created a connection registry yet.  Keep
    # the complete legacy catalog here: it is what the old deployment exposed
    # and, more importantly, makes startup independent of whether another
    # imported module initialized the runtime before CEREBELLUM_SYSTEM0_LEGACY
    # was set by a test or an embedding process.  Explicit registries remain
    # capability-owned by their adapters and only receive the two built-in
    # simulator placeholders below.
    _implicit_default_registry = (
        not _SYSTEM0_REGISTRY_EXPLICIT
        and _default_id == DEFAULT_SYSTEM0_ID
        and set(SYSTEM0_REGISTRY.connections) == {DEFAULT_SYSTEM0_ID}
    )
    if _implicit_default_registry:
        for _key, _profile in _LEGACY_SYSTEM0_PROFILES.items():
            if _key not in SYSTEM0_BY_ID:
                _install_adapter_profile(copy.deepcopy(_profile))

    # Keep the built-in simulator choices visible even when the local
    # connection file currently contains only the physical adapter.  These
    # are deliberately unconfigured placeholders: they carry no stale
    # capabilities and cannot be activated until the operator supplies an
    # adapter address through POST /system0/configure.
    for _preset_id in ("manaenv", "robodojo"):
        # Preserve the intentionally minimal catalog for arbitrary custom
        # adapter IDs used by deployments/tests; the built-in physical
        # default gets the simulator presets even before a registry file is
        # created so the operator can configure them from the WebUI.
        if _implicit_default_registry:
            continue
        if not (_SYSTEM0_REGISTRY_EXPLICIT or _default_id == DEFAULT_SYSTEM0_ID):
            break
        if _preset_id in SYSTEM0_BY_ID or _preset_id not in _LEGACY_SYSTEM0_PROFILES:
            continue
        _preset = copy.deepcopy(_LEGACY_SYSTEM0_PROFILES[_preset_id])
        _preset.update(
            status="planned",
            descriptor_source="unconfigured",
            discovery_error="尚未配置 motion gRPC 地址",
            checks=(),
            connection={"motion_addr": "", "media_stream_base": "", "configured": False},
        )
        _install_adapter_profile(_preset)








SYSTEM0_SELECTION_ERROR = None
_system0 = _load_system0()
if not SYSTEM0_REGISTRY.connections and not SYSTEM0_LEGACY:
    # Retain the settings anchor while beginning with both device roles unbound.
    _system0.update(master={"system0": None}, slave={"system0": None}, slave_explicit=True)
_system0_inputs = InputPool()
_system0_inputs.sync(SYSTEM0_REGISTRY.connections, SYSTEM0_BY_ID)

# ----------------------------------------------------------------------------
# 任务提交表单草稿（浏览器托管）：WebUI 每次编辑(防抖)把「指令字段 + Plan 队列
# 步骤」同步到本文件,大脑/Agent 经 GET /plan-draft 或 GET /ui-config 读取,回答
# 「页面上现在填了什么」。托管即账本:平台不消费草稿(run 仍用操作员当次提交的
# 车身),写入失败只 4xx/5xx 应答,绝不影响表单本机 localStorage 备份。
# ----------------------------------------------------------------------------
PLAN_DRAFT_PATH = os.environ.get(
    "CEREBELLUM_PLAN_DRAFT_PATH", data_path("plan_draft.json")
)
PLAN_DRAFT_LOCK = threading.RLock()


def _clean_draft_text(value, max_len):
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_len]


# 指令计划域已下沉 domains/plan_edit.py（2026-09 拆分）：plan.json 读口、改签与草稿清洗。
# 历史下划线名原样再导入——server 侧调用点与测试（server._plan_edit_payload /
# server._plan_snapshot 等）零改动；被读的跨域状态由子模块在调用时经 server 取。
from domains.plan_edit import (  # noqa: E402
    _sanitize_plan_draft,
    _PLAN_LOAD_CACHE,
    _plan_snapshot,
    _PLAN_EDIT_OPS,
    _plan_response,
    _plan_task_context,
    _plan_get_payload,
    _plan_edit_payload,
)


def _plan_draft_snapshot():
    with PLAN_DRAFT_LOCK:
        return json_store.read_dict(PLAN_DRAFT_PATH)


def _post_plan_draft(req):
    try:
        draft = _sanitize_plan_draft(req)
        with PLAN_DRAFT_LOCK:
            json_store.write_json(PLAN_DRAFT_PATH, draft)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 400
    except OSError as exc:
        return {"ok": False, "error": f"draft write failed: {exc}"}, 500
    return {"ok": True, "draft": draft}, 200


# ----------------------------------------------------------------------------
# 浏览器偏好影子(纯 WebUI 偏好键的页面真值托管):这些键页面现行值="
# localStorage 优先、settings 只水合空缺",平台默认答复不了「页面上现在是
# 什么」——浏览器把现行值防抖 POST 进来,平台只托管不消费(与 plan-draft
# 同款账本纪律),Agent 经 /ui-prefs 或 /page 读口合并:键在影子=页面真值,
# 不在=平台默认即页面值。白名单与类型/取值带以 param_registry 为单一声明
# (UI_PREF_KEYS),unknown 键静默丢弃、数值钳带——浏览器是友好调用方,
# 错形不 4xx 打扰操作员。
# ----------------------------------------------------------------------------
UI_PREFS_PATH = os.environ.get(
    "CEREBELLUM_UI_PREFS_PATH", data_path("ui_prefs.json")
)
UI_PREFS_LOCK = threading.RLock()


# 设置与 UI 配置域已下沉 domains/settings_ui.py（2026-09 拆分）：/config 读口、/ui-prefs 读写、
# 控制台首屏配置聚合。历史下划线名原样再导入——server 侧调用点与测试（server._config_payload /
# server._post_ui_prefs 等）零改动；路径常量仍留 server.py，子模块在调用时经 server 取。
from domains.settings_ui import (  # noqa: E402
    _sanitize_ui_pref,
    _sanitize_ui_prefs,
    _ui_prefs_snapshot,
    _post_ui_prefs,
    _ui_config_payload,
    _config_payload,
    _judge_interval_s_default,
)


# ----------------------------------------------------------------------------
# XR-Harness(大脑)接入配置:基座模型 URL/模型名/API Key + 「启用大脑」总开关。
# 账本分两层:本 JSON(平台持久;GET 只回尾号不回明文)+ 拉起器 env 文件
# (brain-launcher.env,拉起器启动自愈加载)——保存即同步改写 env 三个
# XR_MODEL_* 键,其余行(XR_CEREBELLUM_URL/TLS 等)原样保留。启用前置联通性
# 自检:/xr-harness/probe 探不过页面不放开总开关,避免拉起一个空转大脑。
# ----------------------------------------------------------------------------
XRH_CONFIG_PATH = os.environ.get(
    "CEREBELLUM_XRH_CONFIG_PATH", data_path("xr_harness.json")
)
XRH_ENV_PATH = os.environ.get(
    "CEREBELLUM_BRAIN_ENV_PATH", data_path("brain-launcher.env")
)
# XR-Harness 拉起器域已下沉 domains/xr_harness.py（2026-09 拆分）：配置/环境文件读写、
# 线上协议适配与对 harness 的 RPC、三个入口（POST /xr-harness、重启拉起器、探针）。
# 历史下划线名原样再导入——server 侧调用点与测试（server._xr_harness_load /
# server._xr_harness_probe / server._post_xr_harness 等）零改动；被读的路径常量
# （XRH_CONFIG_PATH / XRH_ENV_PATH）仍留本文件，子模块在调用时经 server 取。
from domains.xr_harness import (  # noqa: E402
    XRH_LOCK,
    _xr_harness_fix_ownership,
    XRH_ENV_KEYS,
    _xr_harness_seed_from_env,
    _xr_harness_load,
    _xr_harness_public,
    _xr_harness_validate,
    _xr_harness_sync_env,
    _model_base_for_wire,
    _model_listing_url,
    XRH_RUNTIME_TIMEOUT_S,
    XRH_PROVIDER_ID,
    _xrh_origin,
    _xrh_rpc,
    _xrh_settings_namespace,
    _xrh_minimal_model,
    _xrh_apply_settings_once,
    _xr_harness_apply_runtime,
    _post_xr_harness,
    _xr_harness_reload_launcher,
    _xr_harness_probe,
)










def _rap_control_plan(*, follow=False, execution_source=None, prefer_native=True):
    from cerebellum_robot.rap_control import plan
    from data_sources.run_source import DeviceSource
    from data_sources.selected_read_source import read_source
    import rap_discovery
    import copy
    execution_source = execution_source or read_source(sys.modules[__name__])
    if getattr(execution_source, 'selection_error', ''):
        raise ValueError(execution_source.selection_error)
    selection_error = str(getattr(sys.modules[__name__], "SYSTEM0_SELECTION_ERROR", "") or "")
    if selection_error and execution_source is None:
        raise ValueError("System0 选择已失效，已拒绝遥操作/动作；请在 /system0 显式重选：" + selection_error)
    with SYSTEM0_LOCK:
        choices = system0_devices.merge_selection(_system0)
        keys = [choices[side]["system0"] for side in ("master", "slave")]
        profiles = [copy.deepcopy(SYSTEM0_BY_ID.get(key, {})) for key in keys]
        connections = [copy.deepcopy(SYSTEM0_REGISTRY.connections.get(key, {})) for key in keys]
        reverse = bool(_system0.get("gripper_reverse"))
        teleop = copy.deepcopy(_system0.get("teleop") or {})
    if execution_source is not None:
        profiles[1] = execution_source.control_profile()
        connections[1] = profiles[1]["connection"]
    if not all(connections):
        raise ValueError("请先选择已连接的 RAP 输入端和执行端")
    for index, (profile, connection) in enumerate(zip(profiles, connections)):
        profile["connection"] = connection
        if index == 0 or execution_source is None:
            profile["descriptor"] = rap_discovery.describe_input(copy.deepcopy(connection))
    if follow:
        descriptor = profiles[1].get("descriptor") or {}
        if ((descriptor.get("capabilities") or {}).get("master_follow_available") is False
                or str(descriptor.get("motion_contract") or "").startswith("rap://robodojo/")):
            raise ValueError("所选执行端未提供主从跟随路径；请关闭主从跟随")
    result = plan(*profiles, follow=follow, reverse_gripper=reverse,
                  input_mode=str(teleop.get("input_mode") or "handles"),
                  input_role=str(teleop.get("input_role") or "master"), prefer_native=prefer_native)
    if execution_source is not None:
        input_source = DeviceSource.capture(
            machine_id=keys[0],
            motion_addr=connections[0]["motion_addr"], media_stream_base="", profile=profiles[0])
        result["expected_sources"] = {
            **input_source.command_sources(), **execution_source.command_sources()}
    return result


def _vla_rap_pose_frame(*, execution_source=None):
    """Only an explicitly calibrated transform from this execution profile."""
    from data_sources.run_source import vla_pose_frame
    from data_sources.selected_read_source import read_source
    return vla_pose_frame(execution_source or read_source(sys.modules[__name__]))


def _write_follow_config(task_id, config):
    # Update scope before the worker can observe a new paired-device config.
    if config and _command_service is not None:
        source_args = ({"expected_sources": config["expected_sources"]}
                       if config.get("expected_sources") else {})
        _command_service.allow_task_devices(task_id, (config["source"], config["destination"]), **source_args)
    from cerebellum_robot.rap_control import with_follow_reference
    import motion_client
    path = _run_file(task_id, "rap-follow.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    previous = json_store.read_json(path)
    if previous and previous.get("pose_reference") and config == {
            key: value for key, value in previous.items() if key != "pose_reference"}:
        return path
    config = with_follow_reference(config, motion_client.stub_raw)
    json_store.write_json(path, config)
    return path


def _teleop_settings_payload(req):
    """遥操输入方式/输入臂设置：只允许所选主端能力矩阵里真实可用的组合。"""
    if not isinstance(req, dict):
        return {"ok": False, "error": "invalid json"}, 400
    unknown = set(req) - {"input_mode", "input_role"}
    if unknown:
        return {"ok": False, "error": f"unknown teleop settings: {sorted(unknown)}"}, 400
    from cerebellum.platform import system0_requirements
    with SYSTEM0_LOCK:
        devices = system0_devices.merge_selection(_system0)
        master_id = (devices.get("master") or {}).get("system0")
        profile = SYSTEM0_BY_ID.get(master_id) or {}
        descriptor = profile.get("descriptor") or {}
        modes = system0_requirements.input_modes(descriptor)
        previous = dict(_system0.get("teleop") or {})
        mode = str(req.get("input_mode", previous.get("input_mode") or "handles"))
        role = str(req.get("input_role", previous.get("input_role") or "master"))
        if mode not in ("handles", "pose_source", "joint_source"):
            return {"ok": False, "error": "input_mode must be handles/pose_source/joint_source"}, 400
        if not modes.get(mode):
            return {"ok": False, "error": f"selected master does not support input_mode={mode}"}, 400
        if mode == "handles" and role != "master":
            return {"ok": False, "error": "handles input only supports the master arm role"}, 400
        if role not in ("master", "slave"):
            return {"ok": False, "error": "input_role must be master/slave"}, 400
        if modes.get("source_roles") and role not in modes["source_roles"]:
            return {"ok": False, "error": f"selected master has no {role} arm role"}, 400
        with SYSTEM0_LOCK:
            _system0.setdefault("teleop", {}).update(input_mode=mode, input_role=role)
            _system0["updated_at"] = time.time()
            json_store.write_json(SYSTEM0_PATH, _system0, fsync=True)
    return _system0_snapshot(), 200


def _master_follow_payload(enabled):
    """Platform policy; the worker adds target arms to its next ExecuteAction."""
    enabled = bool(enabled)
    try:
        config = _rap_control_plan(follow=True) if enabled else None
        with _state_lock:
            task_id = _active.get("task_id")
        if task_id:
            _write_follow_config(task_id, config)
            with _state_lock:
                _active["master_follow"] = enabled
        with SETTINGS_LOCK:
            _settings["master_follow"] = enabled
            _write_settings(dict(_settings))
        return {"ok": True, "enabled": enabled, "applied": False, "pending": True,
                "detail": "下一段模型动作生效" if task_id else "下一次模型任务生效"}, 200
    except (ValueError, OSError, RuntimeError, grpc.RpcError) as exc:
        return {"ok": False, "error": str(exc)}, 400


def _capture_home_ref(*, motion_addr=None):
    """当前双臂末端位置（GetState end_pose 前 3 分量，米扁平表
    [lx, ly, lz, rx, ry, rz] 恒 6 元，4 位取整）。

    RPC/协议失败原样抛异常（调用方按自己的口径翻译）；读数为空/非有限
    返回 None——失联中立：不是标定证据，绝不写球心。只读 GetState，
    绝不动机械臂。/home-judge/calibrate 端点与「关节归零自动标定」共用
    这一条读数链。"""
    stub, timeout = (_stub(timeout=2.0) if motion_addr is None else
                     _stub(timeout=2.0, motion_addr=motion_addr))
    resp = stub.GetState(GetStateRequest(), timeout=timeout)
    if getattr(resp, "error", ""):
        raise RuntimeError(str(resp.error))
    left = [float(v) for v in (resp.left.end_pose or ())][:3]
    right = [float(v) for v in (resp.right.end_pose or ())][:3]
    if len(left) < 3 or len(right) < 3 \
            or not all(math.isfinite(v) for v in (*left, *right)):
        return None
    return [round(v, 4) for v in (*left, *right)]


def _write_home_ref(ref):
    """home 球心落盘（settings 仓单一写入点）：None = 清除（回关节零位判定）。
    OSError 原样抛出（调用方按自己的口径翻译）。"""
    with SETTINGS_LOCK:
        _settings["home_judge_ref_pos"] = ref
        _write_settings(dict(_settings))


def _auto_calibrate_home_ref(task_id: str, *, execution_source=None) -> None:
    """关节归零自动标定（settings home_judge_auto_calibrate=on 时由归零后台
    线程调用）：ReturnHome 到位后立刻把当前双臂末端位置写为 home 球心。
    best-effort：任何失败只记日志——标定绝不能反过来弄坏已完成的归零。
    球心是 run 发车快照语义：本次写入对下一条 run 起生效，已在场 run
    不回推（与手动标定同一口径）。"""
    try:
        ref = (_capture_home_ref() if execution_source is None else
               _capture_home_ref(motion_addr=execution_source.motion_addr))
    except Exception as exc:
        print(f"[auto-home] run {task_id}: 自动标定读位姿失败 "
              f"({type(exc).__name__}: {exc})（归零已完成，球心保持旧值）",
              flush=True)
        return
    if ref is None:
        print(f"[auto-home] run {task_id}: 自动标定跳过——位姿读数为空/非有限"
              "（归零已完成，球心保持旧值）", flush=True)
        return
    try:
        _write_home_ref(ref)
    except OSError as exc:
        print(f"[auto-home] run {task_id}: 自动标定落盘失败 ({exc})"
              "（归零已完成，球心保持旧值）", flush=True)
        return
    left = ", ".join(f"{v:.4f}" for v in ref[:3])
    right = ", ".join(f"{v:.4f}" for v in ref[3:])
    print(f"[auto-home] run {task_id}: 关节归零到位，home 球心已自动重标 "
          f"左({left}) 右({right})（下一条 run 起生效）", flush=True)


def _home_judge_calibrate_payload(clear=False):
    """POST /home-judge/calibrate（位姿球 v7）：把当前双臂**末端位置**（GetState
    end_pose 前 3 分量，米）存为归位判断的 home 球心（settings 仓持久化，
    扁平表 [lx, ly, lz, rx, ry, rz] 恒 6 元）。clear=true 清除球心 → 回到
    按关节编码器零位判定（老行为）。

    动机：平台「归零」(ReturnHome) 归零到的是笛卡尔 home 位姿，IK 稳态解
    不唯一——同一 home 位姿下 joint4/joint5 能漂 ±9~12°，关节空间判定
    怎么调容差都糊不住。位姿球与归零目标同一空间：「两臂末端位置各落
    球心 ± 半径」（只看 xyz，不看朝向/夹爪），IK 散射在结构上不可见
    （实机归零落地位置散布 ≤4mm，默认半径 2cm ≈ 5× 裕量）。球心随 run
    发车快照生效（_active 回声/watcher argv），对已在场 run
    不回推。只读 GetState，绝不动机械臂。"""
    if clear:
        try:
            _write_home_ref(None)
        except OSError as exc:
            return {"ok": False, "error": f"settings write failed: {exc}"}, 500
        return {"ok": True, "home_judge_ref_pos": None,
                "detail": "已清除 home 球心——归位判断回落按关节编码器零位判定"}, 200
    try:
        ref = _capture_home_ref()
    except Exception as exc:
        return {"ok": False,
                "error": f"GetState 读当前位姿失败（{type(exc).__name__}: {exc}）"}, 502
    if ref is None:
        return {"ok": False,
                "error": "GetState 双臂末端位姿读数为空/非有限，无法标定"}, 502
    try:
        _write_home_ref(ref)
        with SETTINGS_LOCK:
            pos_tol_m = float(_settings.get("home_judge_pos_tol_m")
                              or home_judge.DEFAULT_POS_TOLERANCE_M)
    except OSError as exc:
        return {"ok": False, "error": f"settings write failed: {exc}"}, 500
    return {"ok": True, "home_judge_ref_pos": ref,
            "left": ref[:3], "right": ref[3:],
            "pos_tol_m": pos_tol_m,
            "detail": ("已把当前双臂末端位置存为 home 球心——下一条 run 起，"
                       "归位判断按 两臂末端落球（半径 "
                       f"{round(pos_tol_m * 100, 1)}cm）判定；"
                       "对已在场 run 不生效")}, 200


def _gripper_zero_calibrate_payload(system0_id=None):
    """在**指定那台 RAP 机**上跑抓夹零点校准（2026-10-27 用户定调）。

    这是每台注册机自己的能力（夹爪零点漂移是那台机器的硬件事实），不是平台
    能力——所以入口从「平台设置」挪到「System 0 执行层 → 每台机的详情弹窗」，
    并支持按 system0_id 寻址；不给 id 时沿用当前选中的执行端（老行为兼容）。
    """
    stub = motion_client.stub(_system0_motion_addr(system0_id))
    request = CalibrateGripperZeroRequest(
        request_id=f"platform-gripper-zero-{int(time.time())}",
    )
    try:
        response = stub.CalibrateGripperZero(request, timeout=75.0)
    except grpc.RpcError as exc:
        code = exc.code() if hasattr(exc, "code") else None
        try:
            detail = str(exc.details() or "")
        except Exception:  # noqa: BLE001
            detail = ""
        if code == grpc.StatusCode.RESOURCE_EXHAUSTED:
            return {"ok": False,
                    "error": "有其它运动/校准在跑，抓夹零点校准被拒",
                    "detail": detail}, 409
        return {"ok": False, "error": f"运动链路不可用（{code}）",
                "detail": detail}, 502

    payload = {
        "ok": bool(response.ok), "error": response.error,
        "request_id": response.request_id, "elapsed_ms": response.elapsed_ms,
        "detail": "校准完成" if response.ok else (response.error or "校准失败"),
    }
    return payload, 200




# REMOVED_RUN_FIELDS（已移除的 /run 字段清单 → 显式 400）与判定 VLM 默认
# VLM_BASE_URL_DEFAULT / VLM_MODEL_DEFAULT 已随 /run 验证段平移 run_request.py
# （Step 3/4 拆分；server 经 import 别名继续用于 /config 报告与发射命令行）。
# How long /run waits for proof the vendor driver initialized (cycle_validated) or failed,
# before returning an ambiguous "accepted, unconfirmed" so the brain isn't blocked indefinitely.
STARTUP_TIMEOUT = float(os.environ.get("CEREBELLUM_STARTUP_TIMEOUT", "12"))
# Fast admission decouples the control-plane acknowledgement from child/VLA
# readiness.  The robot preflight and all authorization gates still complete
# before acceptance; process/VLA initialization continues in the run thread and
# is exposed through ``startup_state``.  Set to 0 for legacy synchronous clients.
RUN_FAST_ACCEPT = str(os.environ.get("XR_RUN_FAST_ACCEPT", "1")).strip().lower() \
    not in {"0", "false", "off", "no"}
# Grace given to the watcher to finish its (now fast, memory-only) _finalize + mail before the
# cerebellum reaps it. Generous so a healthy terminal report always lands.
REAP_GRACE_S = float(os.environ.get("CEREBELLUM_REAP_GRACE_S", "20"))
# Start-delay tiered by run_mode: joint keeps the watcher's 3.0s default (VLA is
# moving, frames must settle); run_mode=watcher has NO motion phase — every frame
# is judgeable from the first capture, so 3s is pure waste before the first judge.
WATCHER_ONLY_START_DELAY_S = float(
    os.environ.get("CEREBELLUM_WATCHER_ONLY_START_DELAY_S", "1.0"))

# VLM picture-judge defaults reported by GET /config. They MIRROR watcher's own argparse
# chain (VLM_WATCHER_* first, then the OS-configured main base model address); POST /run
# per-call fields win over all of these. The watcher resolves the chain itself — this is only
# the report the UI shows as placeholders, and it must stay in sync with watcher/main.py.
# 出厂不内置任何 watcher 判定端点（旧硬编码网关 / kimi-k3 已移除）：链上为空 =
# 未配置，Link（Kimi VLM）判定必须由请求字段、保存的平台默认或部署 env 显式提供，
# /run 会对此返回 400 而不是借旧默认起跑。
VLM_API_KEY_SET = bool(
    os.environ.get("VLM_WATCHER_API_KEY") or os.environ.get("CEREBELLUM_VLM_API_KEY")
)

# ASR（语音识别纠偏，§4.2 人工纠偏弹窗的语音输入）：浏览器上传 PCM/WAV，
# 平台通过实例配套 Python SDK 连接独立部署的 FunASRNano typed WebSocket 服务。
# 地址回落链：请求头 X-Cerebellum-ASR-URL（操作员在运行表单手工填写，优先）>
# settings 保存的平台默认 asr_url（系统设置「保存为默认」写入）>
# Recording retention and metadata for speech input.
from routes.asr_relay import (  # noqa: E402
    _asr_audio_retain,
    _asr_audio_retain_info,
    _asr_capabilities_payload,
    _asr_log_write,
    _asr_marker_payload,
    _asr_payload,
    _asr_url,
    _asr_used_write,
    _normalize_asr_url,
    _retained_audio_names,
)


ASR_MAX_BYTES = 10 * 1024 * 1024


# ─── 大脑反向代理（/xbrain/* 与 /xbrain-ctl/*）+ XRH 桥（/xxrh/*）─────────────
# WebUI 的「大脑对话」侧栏/拉起器经 :5006 同源访问大脑服务与大脑拉起器——浏览器
# 不再直连 5058/5059，token 也因此不必下发前端（代理侧注入）。目标只取 env 的
# scheme://host:port（部署默认 5058/5059，env 逐请求解析，现场热改立即生效）；
# 前缀剥离规则统一："/xbrain/events" → "/events"、裸 "/xbrain" → "/"，query 原样
# 保留。大脑鉴权是 Authorization: Bearer 或 ?token=：客户端没带 Authorization 时
# 代理补 Bearer（只补 /xbrain/*——拉起器链路不在本纪律内）；token 惰性解析一次，
# env 直给 > token 文件候选首个存在且非空；全无 = 大脑开放跑，代理不加头。
# /xxrh/* 是 XRH 桥（xr-xrh-bridge）的同源挂载：回环明文、自身无鉴权——XRH Web
# 前端与 /api/* 都住在桥自己的 /xxrh 挂载前缀下，代理**路径原样对透**（不剥前缀，
# 详见 _brain_proxy_target）；不注入 Bearer（桥没有 token 可验），鉴权纪律同
# /xbrain-ctl：安全边界就是平台的 TLS 边缘。
# 大脑反代与 XRH 桥已下沉 domains/brain_proxy.py（2026-09 拆分）：/xbrain*、/xbrain-ctl*、
# /xxrh* 的反代与 WebSocket 中继、token 注入、XRH 前端地址重写。历史下划线名原样再导入
# ——server 侧调用点（Handler 的四个分支）零改动；被读的模块级状态由子模块经 server 取。
from domains.brain_proxy import (  # noqa: E402
    BRAIN_URL_DEFAULT,
    BRAIN_CTL_URL_DEFAULT,
    XRH_HARNESS_URL_DEFAULT,
    XRH_BRIDGE_URL_DEFAULT,
    _BRAIN_TOKEN_FILES_DEFAULT,
    _BRAIN_TOKEN_CACHE,
    _BRAIN_TOKEN_LOCK,
    _BRAIN_PROXY_REQUEST_SKIP,
    _BRAIN_PROXY_RESPONSE_SKIP,
    _brain_url,
    _brain_ctl_url,
    _xrh_bridge_url,
    _brain_token,
    _brain_proxy_target,
    _XRH_PROXY_PREFIX,
    _rewrite_xrh_html,
    _rewrite_xrh_response_header,
    _proxy_brain,
    _XRH_WS_PATHS,
    _XRH_WS_FORWARD_HEADERS,
    _xrh_ws_relay,
)


# _tri_bool（tri-state 布尔读取）与 _resolve_takeover_run_options（主从跟随/
# 回放选项解析，签名追加 settings_snapshot 参数）已平移 run_request.py，经下方
# import 别名保住（/run 发射参数组装与接管回放路径仍在用）。

def _float_or(value, default):
    """Best-effort float for settings payloads; unparseable/missing -> default."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# _TAKEOVER_REPLAY_SPEED_DEFAULT（回放速度缺省 3.0）与 _resolve_takeover_replay_speed
# （回放速度解析/校验）已平移 run_request.py（Step 3/4 拆分），接管回放路径经下方
# import 别名继续使用。

# Observability (the /logs /mail /tasks /watcher-tasks GETs). The mail outbox is the
# inter-component channel of record for test runs — spooled on the mounted volume too,
# so the mail history outlives container restarts like the per-task logs.
MAIL_OUTBOX = os.environ.get(
    "CEREBELLUM_MAIL_OUTBOX", data_path("cerebellum_mail.jsonl")
)
# 收件持久 mailbox 与主通道重试队列（mail node P0）：server 是长寿命节点宿主，
# 收件先落盘再分发（重启不丢、可审计），fallback 件等主通道发件失败入持久
# 重试队列由后台 worker 退避重投。两者与 outbox 同卷持久。
MAILBOX_ROOT = os.environ.get(
    "CEREBELLUM_MAILBOX_ROOT", data_path("cerebellum_mailbox")
)
MAIL_RETRY_ROOT = os.environ.get(
    "CEREBELLUM_MAIL_RETRY_ROOT", data_path("cerebellum_mail_retry")
)
_MAIL_NODE = None


def mail_node():
    """进程级懒单例 (Mailbox, RetryQueue)；worker 在首次使用时启动。

    单测隔离：重绑 MAILBOX_ROOT/MAIL_RETRY_ROOT 后把 _MAIL_NODE 置 None 即
    重建；RetryQueue 自带 start/stop 与直接 tick()（测试不走后台线程）。
    """
    global _MAIL_NODE
    if _MAIL_NODE is None:
        node = (mail_store.Mailbox(MAILBOX_ROOT),
                RetryQueue(MAIL_RETRY_ROOT, poster=post_envelope))
        node[1].start()
        _MAIL_NODE = node
        # 订阅推送中继：尾随 outbox，把新邮件 fan-out 给已注册的 webhook 订阅。
        # 幂等；订阅为空时几乎零开销（每秒一次 stat）。
        try:
            mail_subscribers.start_relay(outbox_path=MAIL_OUTBOX)
        except Exception as exc:  # noqa: BLE001 - 中继失败不影响平台
            print(f"[mail] subscriber relay 未启动：{type(exc).__name__}: {exc}", flush=True)
    return _MAIL_NODE
# A single /logs|/mail read serves at most the LAST 128KB of the file (with truncated=true,
# so the caller's byte cursor can jump over the skipped middle instead of resyncing forever).
LOG_READ_MAX_BYTES = 128 * 1024
TASKS_LIST_CAP = 50
# task_id becomes a filename component — whitelist the charset so the /logs?task_id= hooks
# can't walk out of /tmp. task_ids minted here (run-<hex>) and the brain's already match.
# _TASK_ID_RE / _valid_task_id（task_id 白名单）已平移 run_request.py，经下方 import
# 别名保住（/logs /tasks /groups 等端点与 /run 校验共用同一份规则）。
# task_id -> launch timestamp of the run that (re)created its log files. A re-run of the SAME
# task_id truncates the logs, which a byte cursor cannot see (its offset may still be < the new
# size); /logs echoes this stamp so tailing clients can detect the rerun and restart from 0.
_TASK_GENERATIONS: dict = {}


# Per-task artifact layout: <RUNS_ROOT>/<task_id>/{run.json, vla.log, watcher.log,
# exit.json}. The two stdout files are opened "w" at launch; run.json gets a patch at
# launch and a final patch at reap. Pre-existing /tmp/vla_{run,watch}_<id>.log files
# (written by older server versions) are still served as a fallback so history doesn't
# go blank right after an upgrade.
def _run_dir(task_id):
    if not _valid_task_id(task_id):
        raise ValueError("invalid task_id")
    return os.path.join(RUNS_ROOT, task_id)


def _run_file(task_id, name):
    return os.path.join(_run_dir(task_id), name)


# 同 task_id 重跑 = 新 audit generation，与 vla.log/watcher.log 的发射期
# 截断同语义。追加式逐 run 台账必须整批重置（对抗评审修复）：takeover 两档
# 之外，asr_markers/asr_used（进程内 HTTP handler 追加）与 robot_rpc.jsonl
# （随 run 生命周期追加）同样会把旧代语音窗口/VLA 事件泄入新 run 的时间线
# 与录制包。monitor_inbox.jsonl（监视进程追加、Link 判定/终报当证据读，
# 无代际过滤）同罪不赦——旧代中期叙述与 tier=long 压缩邮件会顶成新 run 的
# 首轮判定证据与「长期记忆」。发射期删除发生在子进程 spawn / 任何 asr 写入
# 之前，写者此时必已停，直接删即可。
_RERUN_RESET_AUDIT_FILES = (
    "takeover.jsonl", "takeover_trajectory.jsonl",
    "asr_markers.jsonl", "asr_used.jsonl", "robot_rpc.jsonl",
    "monitor_inbox.jsonl",
)
# Canonical runtime projections are generation scoped too, but remain a
# separate list so the legacy five-file public constant stays compatible with
# older tooling that enumerates the historical append ledgers.
_RERUN_RESET_RUNTIME_FILES = ("runtime-events.jsonl", "runtime.json")


def _reset_rerun_audit_files(run_dir):
    for name in (*_RERUN_RESET_AUDIT_FILES, *_RERUN_RESET_RUNTIME_FILES):
        try:
            os.remove(os.path.join(run_dir, name))
        except OSError:
            pass


def _stream_path(task_id, stream):
    fresh = _run_file(task_id, "vla.log" if stream == "vla" else "watcher.log")
    if os.path.exists(fresh):
        return fresh
    basename = f"vla_run_{task_id}.log" if stream == "vla" else f"vla_watch_{task_id}.log"
    legacy = os.path.join(data_roots.LEGACY_TASK_LOG_ROOT, basename)
    return legacy if os.path.exists(legacy) else fresh


def _exit_path(task_id):
    fresh = _run_file(task_id, "exit.json")
    return fresh if os.path.exists(fresh) else os.path.join(
        data_roots.LEGACY_TASK_LOG_ROOT, f"vla_exit_{task_id}.json")


def _run_meta_patch(task_id, patch):
    """Merge `patch` into the task's run.json (created at launch with the run params,
    topped up at reap with rc / ended_at / verdict)."""
    path = _run_file(task_id, "run.json")
    meta = json_store.read_dict(path) or {}
    meta.update(patch)
    try:
        _write_json(path, meta)
    except OSError:
        pass


# Long-horizon task groups (长程任务 二级关联). A /run carrying group_id[/group_name]
# becomes a member of the group; runs without one stay 零散. group_id is the stable
# primary key (server-minted grp-<hex> or a caller-supplied id under the same charset
# whitelist as task_id); group_name is only a display label — the same name may be
# reused across days/tests and each gets its own group_id. The registry entry holds the
# canonical name + member list + closed_at so closing/renaming never rewrites member
# run.json files. A group closes ONLY on an explicit operator call (no timeout
# heuristic: a mid-flow pause must not silently end the story).
# 组注册表的只读取视图（GROUPS_ROOT / GROUP_NAME_MAX / _valid_group_id /
# _group_path / _load_group）已平移 run_request.py（/run 409 group_closed 判定在
# 那边）；server 的写侧（_group_attach/_group_close/_groups_payload）经下方
# import 别名复用同一份路径规则。
_GROUPS_LOCK = threading.Lock()

# ─── 大脑权威长期记忆的小脑副本（§分层模型） ──────────────────────────────
# LONG_MEMORY_ROOT / MEMORY_LONG_TEXT_MAX 常量与 _memory_long_paths/
# _memory_long_touch/_memory_long_snapshot/_memory_long_write/_memory_long_mail
# 已平移 long_memory.py（Step 4/4 拆分，行为与 wire 协议零变化）；server 经顶部
# import 别名继续使用（/run touch、发射命令行 --long-memory-dir、GET /memory/long
# 与 POST /mail 的 long_memory_update 分支）。scope 白名单 _valid_memory_scope
# 仍由 run_request 提供（/run 与 /memory 端点共用）。


def _group_attach(group_id, group_name, task_id):
    """Append task_id to the group's registry entry (creating the entry for a minted
    group). Returns the registry entry. Called ONLY after _launch_run succeeded — a
    rejected/failed launch must not mint an orphan group; the member's run.json still
    carries group_id/group_name so /tasks grouping keeps working regardless."""
    with _GROUPS_LOCK:
        entry = _load_group(group_id)
        if not isinstance(entry, dict):
            entry = {
                "group_id": group_id,
                "name": group_name or "未命名长程任务",
                "created_at": time.time(),
                "closed_at": None,
                "members": [],
            }
        members = entry.setdefault("members", [])
        if isinstance(members, list) and task_id not in members:
            members.append(task_id)
        entry["updated_at"] = time.time()
        os.makedirs(GROUPS_ROOT, exist_ok=True)
        _write_json(_group_path(group_id), entry)
        return entry


def _group_close(group_id):
    """Operator ends a long-horizon group. Idempotent; returns (entry, http_status)
    with 404 when the group is unknown."""
    with _GROUPS_LOCK:
        entry = _load_group(group_id)
        if not isinstance(entry, dict):
            return None, 404
        if not entry.get("closed_at"):
            entry["closed_at"] = time.time()
            entry["updated_at"] = time.time()
            _write_json(_group_path(group_id), entry)
        return entry, 200


def _group_registry_entries():
    """Every registered long-horizon group entry (unsorted). Shared by /groups and
    the paged /tasks row builder — registry is the canonical grouping source."""
    items = []
    for path in glob.glob(os.path.join(GROUPS_ROOT, "*.json")):
        entry = json_store.read_dict(path)
        if not isinstance(entry, dict):
            continue
        group_id = str(entry.get("group_id") or os.path.splitext(os.path.basename(path))[0])
        if not _valid_group_id(group_id):
            continue
        members = entry.get("members")
        members = members if isinstance(members, list) else []
        items.append({
            "group_id": group_id,
            "name": str(entry.get("name") or "未命名长程任务"),
            "created_at": entry.get("created_at"),
            "updated_at": entry.get("updated_at"),
            "closed_at": entry.get("closed_at"),
            "member_count": len(members),
            "members": members,
        })
    return items


def _groups_payload():
    """All registered long-horizon groups, newest-touched first (the RunForm dropdown
    lists the open ones to continue; history joins by group_id for canonical name +
    closed state)."""
    items = _group_registry_entries()
    items.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or 0, reverse=True)
    return {"groups": items}


def _group_detach(task_id):
    """Prune task_id from every long-horizon group registry entry (task-history GC).
    An entry whose member list empties out is removed wholesale — otherwise the
    RunForm「继续长程任务」dropdown would keep offering phantom groups whose
    entire history was just deleted."""
    with _GROUPS_LOCK:
        for path in glob.glob(os.path.join(GROUPS_ROOT, "*.json")):
            entry = json_store.read_dict(path)
            if not isinstance(entry, dict):
                continue
            members = entry.get("members")
            if not isinstance(members, list) or task_id not in members:
                continue
            members = [m for m in members if m != task_id]
            if not members:
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            entry["members"] = members
            entry["updated_at"] = time.time()
            _write_json(path, entry)


# 任务回放包域（录制启停/回放时间线/资产 allowlist）已平移 recordings.py
# （Step 4/4 拆分，行为与 wire 协议零变化）：RECORDINGS_ROOT、REPLAY_* 、
# RECORD_CAMERA_* 常量与 _recording_dir/_recording_start/_recording_finish/
# _recording_attach_grounding/_recording_asset/_recording_timeline/
# _judge_frame_asset 全在那边，server 经顶部 import 别名继续使用；
# RECORDINGS_ROOT 仍被下方 /tasks 扫描引用。


def _write_json(path, value):
    # 【缓存一致性】人工辅助哨兵的写入必须打穿读侧负缓存：_pending_error_reason
    # 对"文件不存在"有 0.5s 负缓存（见 _HUMAN_ASSIST_SENTINEL_CACHE），若不在
    # 写入侧失效，人工点击落盘后最多 0.5s 快照面仍报 False——写入即清缓存，
    # 下一次 /state 轮询立刻 stat 到新文件。仅命中同一缓存路径才触发，其他
    # JSON 落盘（run.json/manifest 等）零开销。
    # 序列化/原子性本体已平移 json_store.write_json（tmp+os.replace 原子写，
    # ensure_ascii=False + indent=2 + 末尾换行与既往逐字一致）；本壳只保留
    # 哨兵缓存打穿这一 server 侧副作用。
    cached = _HUMAN_ASSIST_SENTINEL_CACHE["path"]
    # 缓存现按（assist, verdict）双哨兵组合键；任一成员写入都必须打穿。
    if path == cached or (isinstance(cached, tuple) and path in cached):
        _HUMAN_ASSIST_SENTINEL_CACHE.update(path=None, key=None, miss_at=0.0)
    json_store.write_json(path, value)


# _recording_start / _recording_attach_grounding / _copy_task_frames /
# _make_recording_videos / _archive_task_files / _recording_finish（含包内
# manifest/state 落盘、视频编码、zip 重建）已平移 recordings.py；
# _recording_finish 拆分后追加 takeover_summary 参数（依赖参数传入，指向
# 下方 _takeover_audit_summary——接管审计域留 server，tests/test_takeover.py
# 以 server.RUNS_ROOT 重绑定护航，不随迁）。两处调用点已同步传参。


# Single-motion serialization.
_run_lock = threading.Lock()
_state_lock = threading.Lock()
_home_operation = None
_home_operation_info = None
_home_last_result = None
# Monotonic stop cutover.  A /stop that arrives after an admission captured
# this value invalidates exactly that admission; a stop that arrives earlier
# is already reflected in the value the next admission captures.
_stop_epoch = 0
# 上一次 run 释放单运动锁的墙钟（monotonic）。收尾编码的「让路门」用它算平台
# 已空闲多久——2026-09-11 实测：下一轮 run 早于上一包收尾启动的 8 次运行全部
# 退化（首 cycle superseded 76–118），空闲 ≥300s 起跑的 13 次干净（1–17）。
_last_run_release_mono = 0.0


def _note_run_released() -> None:
    """记下 run 让出单运动锁的时刻（收尾让路门的唯一时钟）。"""
    global _last_run_release_mono
    _last_run_release_mono = time.monotonic()


def _request_control_refresh() -> None:
    projector = globals().get("_state_projector")
    if projector is not None:
        projector.request_refresh()


def _release_run_lock() -> None:
    """释放单运动锁并打时间戳（所有释放点都必须走这里）。"""
    _note_run_released()
    _run_lock.release()
    _request_control_refresh()


def _launch_idle_s() -> float:
    """平台已空闲秒数：0 = 正忙（run 在跑/刚起），inf = 从来没跑过 run。

    注入给 recordings._recording_finish 的收尾让路门（idle_probe）。判据只看
    「锁是否被持有」与「活动 run 记账」，不看 watcher 等旁路进程——那些不是
    机械臂卡顿的来源，把它们算进来只会让收尾无限推迟。
    """
    if _run_lock.locked() or _home_operation is not None:
        return 0.0
    with _state_lock:
        active = _active.get("task_id")
        teleop = _teleop_state.get("active")
    if active or teleop:
        return 0.0
    if _last_run_release_mono <= 0.0:
        return float("inf")
    return max(0.0, time.monotonic() - _last_run_release_mono)


def _active_task_id():
    """当前活动 run 的 task_id（宿主采样器对轴用；无 run 时 None）。"""
    with _state_lock:
        return _active.get("task_id")
_active = {
    "instruction": None, "task": None, "detail": None, "task_id": None,
    "source": None, "vla_backend": None, "vla_uri": None, "cycles": None,
    # 数采溯源对（任务卡片批次 3b）：本 run 按哪张卡跑 × 谁执行；None = 普通
    # run（大脑调用不带这对字段，形状零变化）。
    "card_id": None,
    "operator_id": None,
    "run_mode": None, "started_at": None, "proc": None,
    # 本 run 的「录制视频」落地值（None = 无活动 run；数据包录制每 run 恒开，
    # 本键只反映视频媒体那一路——/status 据此呈现大号录制计时器）。
    "record_video": None,
    "startup_state": None, "startup_error": None, "startup_ready_at": None,
    "prompt_variant": None,
    # 运动执行方案（model | manual；None = 无活动 run）。manual = 人工遥操，
    # _teleop_state 记录与该 run 同生命周期的厂商遥操任务。
    "execution_scheme": None,
    # Monitor 监视方案本 run 落地值（None = 本 run 无监视）。
    "monitor": None,
    # 兼容旧状态字段；双扳机自动入口已停用，活动 run 恒为 false。
    # master_follow 是启动时已解析并下发的实值。
    "quick_takeover": None,
    "master_follow": None,
    "takeover_replay": None,
    "takeover_replay_speed_ratio": None,
    "home_on_stop_triggers": None,
    # 接管回放调整期并行补录面板入口（true 缺省）：仅回放相位生效，与交权
    # /弹窗门控无关——弹窗的唯一触发源是 takeover_reason_required。
    "takeover_parallel_reason": None,
    # 「覆盖理由必填」矩阵本 run 落地值（四行；接管/失败/完成缺省 False、
    # 纠偏缺省 True = 弹窗等指令）：接管行 true = 按接管即 awaiting_reason
    # 扣门、弹窗等非空理由才交权（等效 mistake「先停再输入」）；false =
    # 弹窗根本不触发、点接管直接交权。失败（error pending）/ 完成
    # （complete pending）/ 纠偏（correction pending）三行语义照旧。
    "takeover_reason_required": None,
    "error_reason_required": None,
    "complete_reason_required": None,
    "correction_reason_required": None,
    # 接管等效判定（系统设置 · 接管）：主开关 + 等效目标。开 = 实体键接管成功
    # 时按目标状态同记一笔人工判定（等效网页按下该判定键，事件底稿标
    # takeover）；关（缺省）= 接管只是接管，回看标识不挂判定。
    "takeover_judge_equivalent": None,
    "takeover_judge_equivalent_state": None,
    # 接管理由面板的两个展示开关（前端读取的快照落地值）：
    #   toast：并行时静默吐司浮窗（True，默认）还是整页弹窗（False）；
    #   auto_send：语音识别完成后自动发送补录（True，默认）还是填入后人工发送。
    "takeover_reason_toast": None,
    "takeover_reason_auto_send": None,
    # Which watcher head judges the active run (vlm | human; None for run_mode=vla).
    "watcher_type": None,
    "watcher_scheme": None,
    "watcher_params": None,
    "watcher_state": None,
    "watcher_progress": None,
    # Which judge process runs when the head is the automatic (vlm) one:
    # 只剩 kimi（watcher 包，Link 判定）——Guard V4/Shadow 已整链移除。
    "watcher_backend": None,
    # Unified 停机权 (tri-state): whether the active run's judge drives stops.
    "enforce_stop": None,
    # 判定状态圈选（本次启用的判定状态；None = 能力全量，旧 run/旧快照语义）。
    # /verdict 与人工辅助 endpoint 按它拒绝未启用状态的点击。
    "watcher_states": None,
    # Effective 连判确认次数 of the active run (human default 1; automatic heads
    # keep their per-runner default when unset). /verdict reads this.
    "confirm_n": None,
    # 指令清单位置（§4.2）：<run>/plan.json；None = 单指令 run。_snapshot 直播
    # 读取该文件给控制台显示子步进度。
    "plan_file": None,
    # Per-run hot configuration channel.  The document is intentionally
    # separate from plan.json so queue edits and model/judge edits have
    # independent revisions and audit trails.
    "runtime_file": None,
    "runtime_revision": None,
    "runtime_overrides": None,
    "human_assist": False,
    # 失败转接管（AI 判定头确认 error 不停机、改走接管流程）；None = 无活动 run。
    "takeover_on_error": None,
    "home_on_stop": None,
}

# Canonical per-run authority registry.  Legacy sentinel files remain as edge
# projections during migration, but all new control-plane operations go through
# this registry and its durable runtime.json/runtime-events.jsonl projections.
# 运行态读写域已下沉 domains/runtime_state.py（2026-09 拆分）：RuntimeOverrides 登记表、
# 落盘与事件流出口、/runtime 读口、初始与编辑载荷。历史下划线名原样再导入——server 侧调用点
# 与测试（server._runtime_for_task / server._runtime_edit_payload 等）零改动。
from domains.runtime_state import (  # noqa: E402
    _runtime_registry_lock,
    _runtime_registry,
    _runtime_live,
    _runtime_mark_live,
    _runtime_mark_inactive,
    _runtime_is_live,
    _runtime_paths,
    _runtime_event_sink,
    _runtime_persist,
    _runtime_for_task,
    _runtime_snapshot_payload,
    _runtime_events_payload,
    _events_payload,
    _runtime_timings_payload,
    _runtime_task_context,
    _runtime_public,
    _runtime_get_payload,
    _runtime_initial_payload,
    _runtime_edit_payload,
)


def _client_event_payload(body):
    """POST /events —— 客户端（控制台）上报的交互事件：键盘 / 按钮 / 弹窗 / 语音。

    判定头与运动环那些进程内事件由各自的日志落盘后归并；这里专收「发生在浏览器/
    操作员手里、别处记不到」的动作，统一落到本 run 的 events.jsonl。
    """
    return run_events.client_event_payload(
        body, task_id=_snapshot().get("active_task_id"))


# 人工遥操（摇操任务）状态。运动执行方案=人工的 run 启动时同步拉起遥操
# 会话（主臂默认走小脑桥 ENDPOSE_TELEOP+soft-pickup，不发厂商 PURE；
# 与接管同链路，夹爪方向遵循 System0 抓夹反转开关）；run 的任何收尾路径
# （自然 / 终止 / 判定终局）统一在这里 STOP，操作员松手后机械臂不滞留
# 在遥操模式。
_teleop_state = {
    "active": False,
    "task_id": None,
    "started_at": None,
}
# 遥操 START/STOP 是跨数秒的状态迁移，不能让 run finally
# 与「取消接管」端点同时发 STOP，也不能让 STOP 穿过尚未记账
# 的 START。单独串行化遥操 RPC，_state_lock 仍只保护内存快照。
_teleop_lock = threading.Lock()

# 人工接管（运动执行方案 model ⇄ 人工遥操）状态。POST /takeover 是切换语义：
# 未接管时对活动的 model run 落接管哨兵（/tmp/vla_takeover_<task_id>），运动环
# 原地悬停交出机械臂（进程/指令清单/cycle 计数全程不变）并落 ack 应答哨兵
# （/tmp/vla_takeover_hold_<task_id>）；run 线程轮询到应答后拉起厂商遥操任务
# （同 manual 方案的 _teleop_start 链路）。接管中再次 POST = 取消接管：STOP 遥
# 操、撤哨兵，悬停中的运动环无缝恢复模型驱动（主从跟随在投时主臂继续镜像从
# 臂；未开跟随则随控制器矩阵回落自然归位）。run 任何收尾路径仍由 _teleop_stop
# 释放遥操。phase：idle（无接管）→ requested（交接中）→ active（人工遥操中）|
# failed（遥操拉起失败——模型已自动恢复驱动，可重试接管）。
_takeover = {
    "task_id": None,
    "phase": "idle",
    "error": None,
    "source": None,
    "session_id": None,
    "requested_at": None,
    "active_at": None,
    # F5.2 (replay-alignment-audit.md 症状 3): ROS 消息 header.stamp 折算的
    # 物理按压时刻（ms）。requested_at 是平台受理时刻——订阅回调排队/线程
    # 派发会把两者拉开几十毫秒；回放要把接管点钉在操作员手上动作的那一帧，
    # 而不是服务端处理时刻。None = 该消息无头戳（老固件）或网页入口。
    "pressed_at_unix_ms": None,
    "replay_enabled": False,
    "replay_cursor_ms": None,
    # Bounds are frozen at the first takeover click.  ReplayStore itself keeps
    # capturing while a model run is alive; without frozen bounds the "forward"
    # edge would move continuously and the operator could scrub into the
    # takeover/replay period instead of stopping at the handoff pose.
    "replay_earliest_ms": None,
    "replay_latest_ms": None,
    "replay_control_active": False,
    "replay_cursor_index": 0.0,
    "replay_cursor_total": 0,
    "replay_cursor_fraction": 0.0,
    "replay_direction": "",
    "replay_speed": 0.0,
    "replay_at_earliest": False,
    "replay_at_latest": False,
    "replay_trajectory_point_count": 0,
    # 接管理由门控（等效 mistake 的「先停再输入」）：reason_mode=modal 时点击接管
    # 机械臂立即悬停、弹窗等理由；理由送达前 awaiting_reason 扣住遥操拉起。
    # parallel = 维持旧体感（立即交权），理由可经 /takeover/reason 并行补录。
    "reason_mode": None,
    "awaiting_reason": False,
    "reason": None,
}
# 接管交接串行化：run 线程的「START 遥操→phase=active」与端点的「取消接管」
# 必须在同一把锁下完成，否则取消可能落在 START 半途中导致状态对不上。
_takeover_lock = threading.Lock()


# ── 系统监视（sysmon）接线 ──────────────────────────────────────────────────
# 单例懒起：import 期不建线程（单测 patch server._sysmon 时不能先把线程跑起来）。
_sysmon = None
_sysmon_lock = threading.Lock()
# 插件包（cerebellum/plugins）：懒起同一把锁；import 期不 import 插件代码。
_plugins = None
_plugins_lock = threading.Lock()
# 影子 Watcher 是独立的显式 profile 家族（不参与 plugins.discover()）：未设置
# CEREBELLUM_SHADOW_WATCHER_PROFILE 时连包都不 import，零后台开销。
_shadow_watchers = None
_shadow_watchers_lock = threading.Lock()
SHADOW_WATCHER_PROFILE_ENV = "CEREBELLUM_SHADOW_WATCHER_PROFILE"
# Production GetState uses a 3s RPC deadline.  stop must be able to wait past
# that bound, otherwise an immediate start sees the still-live read-only
# sampler thread and refuses to start (and never retries on its own).
SHADOW_WATCHER_STOP_TIMEOUT_S = 4.0
# 标准 bag 上传队列 worker 的停止信号（main() 里建；随服务收停）。
_upload_queue_stop = None
_finalize_queue_stop = None


def _plugin_monitor():
    """host_monitor 插件持有的监视器实例（插件未装载/未启动时返回 None）。"""
    try:
        instance = _plugins_registry().instances().get("host_monitor")
    except Exception:  # noqa: BLE001 - 插件通道不可用不影响监视器兜底
        return None
    return getattr(instance, "monitor", None)


def _sysmon_instance(create=None):
    """create: 测试注入替身（None=按真构造）。

    监视器实现已迁入插件包 plugins/host_monitor（见该目录 README）：插件已装载
    时平台直接复用它的实例，保证同一份采样不被起两遍；插件缺席时按老路径自建。
    """
    global _sysmon
    with _sysmon_lock:
        if _sysmon is None:
            if create is not None:
                _sysmon = create()
            else:
                _sysmon = (_plugin_monitor()
                           or sysmon.SystemMonitor(probe=_sysmon_probe))
        return _sysmon


def _sysmon_probe():
    """sysmon 采样线程的平台侧读数——best-effort（抛了 sysmon 自己兜底不记）。
    各 dict 现场快照读（GIL 下单键原子，轻量即可，不做深拷贝），与 /healthz 的
    读口径同源：观测缓存 stats 是「控制链路供给是否挨饿」的直接代理读数。"""
    try:
        obs = _observation_stream().stats()
    except Exception:  # noqa: BLE001
        obs = None
    try:
        platform_rpc = metrics_rpc.REGISTRY.snapshot()
    except Exception:  # noqa: BLE001
        platform_rpc = None
    from cpu_accounting import snapshot
    return {
        "run_busy": _active.get("instruction") is not None,
        "task_id": _active.get("task_id"),
        "takeover_phase": (_takeover.get("phase")
                           if _takeover.get("phase") != "idle" else None),
        "teleop_active": bool((_teleop_state or {}).get("active")),
        "obs": obs,
        "platform_rpc": platform_rpc,
        "scoped_cpu_ns": snapshot(),
    }


def _plugins_registry():
    """插件包装载器单例（cerebellum/plugins）。

    平台在 /opt/xr-cerebellum/platform/，插件包在 /opt/xr-cerebellum/plugins/，
    故先把它挂进 sys.path；import 失败由调用方兜，绝不影响控制面。
    """
    global _plugins
    with _plugins_lock:
        if _plugins is None:
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if root not in sys.path:
                sys.path.insert(0, root)
            import plugins as _plugins_mod
            _plugins = _plugins_mod
        return _plugins


def _extension_profile_is_unified() -> bool:
    return bool(str(os.environ.get(EXTENSION_PROFILE_ENV) or "").strip())


def extension_registry(*, refresh: bool = False):
    """Public boot-registry accessor for every extension consumer.

    Run launch, the shadow service and other kind integrations must resolve
    through this one object.  ``refresh=True`` is reserved for boot/cleanup;
    normal reads never re-parse ``CEREBELLUM_EXTENSION_PROFILE`` or rebuild the
    inventory, so selection cannot change mid-run.
    """
    return _extensions_registry(refresh=refresh)


# Explicit alias for callers that prefer the plural spelling.
extensions_registry = extension_registry


def _sync_extension_statuses(registry) -> None:
    """Copy live plugin/shadow status into the registry without activating."""
    if _plugins is not None:
        try:
            for name, status in _plugins.statuses().items():
                registry.set_status("telemetry", name, status)
        except Exception:  # noqa: BLE001 - inventory remains best-effort
            pass
    if _shadow_watchers is not None:
        try:
            for item in _shadow_watchers.payload().get("plugins", []):
                extension_id = str(item.get("id") or "")
                if extension_id:
                    registry.set_status(
                        "shadow-watcher", extension_id,
                        str(item.get("status") or "unknown"),
                        detail=item.get("error"))
        except Exception:  # noqa: BLE001
            pass


def _provider_inventory_diagnostics() -> tuple[str, ...]:
    """Sanitized VLA/RAP provider diagnostics for the central inventory."""
    values = []
    try:
        from data_sources import vla_registry
        values.extend(vla_registry.provider_inventory_diagnostics())
    except Exception as exc:  # noqa: BLE001 - inventory remains best-effort
        values.append(
            f"VLA provider inventory unavailable: {type(exc).__name__}")
    current = globals().get("SYSTEM0_REGISTRY")
    reader = getattr(current, "provider_diagnostics", None)
    if callable(reader):
        try:
            values.extend((reader() or {}).values())
        except Exception as exc:  # noqa: BLE001
            values.append(
                f"RAP provider inventory unavailable: {type(exc).__name__}")
    try:
        from plugins.device_providers import public_diagnostics
        return public_diagnostics(values)
    except Exception:  # noqa: BLE001 - never expose raw paths on fallback
        return tuple(str(item)[:240] for item in values
                     if str(item or "").strip())


def _extensions_payload():
    """Read-only GET /api/v1/extensions inventory (no secrets or paths)."""
    try:
        registry = _extensions_registry()
        _sync_extension_statuses(registry)
        payload = registry.inventory()
        provider_diagnostics = _provider_inventory_diagnostics()
        if provider_diagnostics:
            # Same sanitizer as the registry; additive field keeps older
            # clients working while surfacing profile/persistent-row conflicts.
            payload["provider_diagnostics"] = list(provider_diagnostics)
            diagnostics = list(payload.get("diagnostics") or [])
            diagnostics.extend(
                item for item in provider_diagnostics
                if item not in diagnostics)
            payload["diagnostics"] = diagnostics
        return payload
    except Exception as exc:  # noqa: BLE001 - fixed contract remains 200
        return {
            "ok": True, "schema": 1, "source": "unavailable",
            "extensions": [], "diagnostics": [
                "extension registry unavailable: " + type(exc).__name__],
        }


def _extension_profile_max_bytes() -> int:
    from plugins.shadow_watchers.profile import MAX_PROFILE_BYTES
    return MAX_PROFILE_BYTES


def _read_managed_profile():
    """Read the managed file; return (public Profile, error, structural).

    A parsed Profile whose candidate references/versions no longer validate is
    returned as-is (public fields only) with diagnostics, so an upgrade never
    replaces the user's saved choices with a different seed.  Only an
    unreadable or structurally invalid document is treated as structural.
    """
    boot = _EXTENSION_PROFILE_BOOT or {}
    path = boot.get("managed_path") or os.path.abspath(
        data_path("extension_profile.json"))
    if not os.path.exists(path):
        return None, None, False
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    from plugins.extensions import (
        _safe_text,
        load_managed_profile_document,
        validate_managed_profile,
    )
    try:
        data, structural = load_managed_profile_document(path)
    except Exception as exc:  # noqa: BLE001 - unreadable/bad JSON is structural
        return None, ("managed extension profile is invalid: "
                      + _safe_text(exc)), True
    if structural:
        return None, ("managed extension profile is invalid: "
                      + structural), True
    try:
        diagnostics = validate_managed_profile(data)
    except Exception as exc:  # noqa: BLE001 - validator failure is structural
        return None, ("managed extension profile validation failed: "
                      + type(exc).__name__), True
    if diagnostics:
        return data, ("managed extension profile is invalid: "
                      + "; ".join(diagnostics[:3])), False
    return data, None, False


def _management_extension_functions():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    from plugins.extensions import (
        legacy_profile_seed,
        profile_from_registry,
        profile_signature,
        validate_managed_profile,
    )
    return (legacy_profile_seed, profile_from_registry,
            profile_signature, validate_managed_profile)


def _legacy_registry_for_management():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    from plugins.extensions import build_registry
    env = {key: value for key, value in os.environ.items()
           if key != EXTENSION_PROFILE_ENV}
    return build_registry(env)


def _extension_management_state() -> dict:
    (legacy_profile_seed, profile_from_registry,
     profile_signature, _validate) = _management_extension_functions()
    boot = _EXTENSION_PROFILE_BOOT or {}
    authority = boot.get("authority", "legacy")
    registry = _extensions_registry()
    boot_profile = (
        legacy_profile_seed(registry) if authority == "legacy"
        else profile_from_registry(registry))
    active_profile = None if authority == "legacy" else boot_profile
    saved_profile = None
    error = None
    structural = False
    if authority != "env":
        saved_profile, error, structural = _read_managed_profile()
        if authority == "managed" and saved_profile is None and error is None:
            error = "managed extension profile is missing"
            structural = True
    if structural and authority == "managed":
        # Truly unreadable/malformed file: the boot registry is fail-closed.
        # Never report that as an intentional "all off" profile.  Candidate or
        # version drift is not structural: the saved document stays visible and
        # active_profile keeps describing what boot actually registered.
        active_profile = None
    if saved_profile is not None:
        draft_profile = saved_profile
    elif authority == "env":
        draft_profile = active_profile
    elif authority == "legacy":
        draft_profile = boot_profile
    else:
        draft_profile = legacy_profile_seed(
            _legacy_registry_for_management())
    pending_restart = False
    if authority != "env":
        if error and saved_profile is None:
            pending_restart = True
        elif saved_profile is not None:
            pending_restart = (
                profile_signature(saved_profile)
                != profile_signature(boot_profile))
    management = {
        "authority": authority,
        "boot_id": _EXTENSION_BOOT_ID,
        "writable": authority != "env",
        "pending_restart": bool(pending_restart),
        "active_profile": active_profile,
        "saved_profile": saved_profile,
        "draft_profile": draft_profile,
        "legacy_shadow_override": bool(
            boot.get("legacy_shadow_override")),
    }
    if error:
        management["error"] = error
    return management


def _extension_management_fallback(exc) -> dict:
    boot = _EXTENSION_PROFILE_BOOT or {}
    authority = boot.get("authority", "legacy")
    return {
        "authority": authority,
        "boot_id": _EXTENSION_BOOT_ID,
        "writable": authority != "env",
        "pending_restart": False,
        "active_profile": None,
        "saved_profile": None,
        "draft_profile": None,
        "legacy_shadow_override": bool(
            boot.get("legacy_shadow_override")),
        "error": "extension management unavailable: "
                 + type(exc).__name__,
    }


def _extensions_manage_payload():
    """GET /api/v1/extensions/manage: inventory + candidates + management."""
    payload = _extensions_payload()
    payload.setdefault("kinds", [])
    diagnostics = payload.setdefault("diagnostics", [])
    try:
        payload["candidates"] = _extensions_registry().candidates_payload()
    except Exception as exc:  # noqa: BLE001 - inventory stays usable
        payload["candidates"] = []
        diagnostics.append(
            "extension candidates unavailable: " + type(exc).__name__)
    try:
        management = _extension_management_state()
    except Exception as exc:  # noqa: BLE001 - fixed 200 contract
        management = _extension_management_fallback(exc)
    saved = management.get("saved_profile")
    if saved and management.get("error") and payload["candidates"]:
        catalog = {(item["kind"], item["id"]) for item in payload["candidates"]}
        management["missing_extensions"] = [
            {"kind": item["kind"], "id": item["id"]}
            for item in saved["extensions"] if (item["kind"], item["id"]) not in catalog
        ]
    payload["management"] = management
    return payload


def _extensions_manage_fallback(exc):
    return {
        "ok": True, "schema": 1, "source": "unavailable",
        "kinds": [], "extensions": [], "diagnostics": [
            "extension management unavailable: " + type(exc).__name__],
        "candidates": [],
        "management": _extension_management_fallback(exc),
    }


def _extension_manage_save(body):
    """POST /api/v1/extensions/manage: validate once, then atomically save."""
    boot = _EXTENSION_PROFILE_BOOT or {}
    if boot.get("authority") == "env":
        return {
            "ok": False,
            "diagnostics": [
                "extension profile is managed by an external environment"],
        }, 409
    if not isinstance(body, dict):
        return {
            "ok": False,
            "diagnostics": ["extension profile top level must be an object"],
        }, 400
    limit = _extension_profile_max_bytes()
    try:
        encoded = json.dumps(body, ensure_ascii=False, indent=2) + "\n"
    except (TypeError, ValueError):
        return {
            "ok": False,
            "diagnostics": ["extension profile is not serializable"],
        }, 400
    if len(encoded.encode("utf-8")) > limit:
        return {
            "ok": False,
            "diagnostics": [
                f"extension profile exceeds {limit} bytes when saved"],
        }, 400
    (legacy_profile_seed, profile_from_registry,
     profile_signature, validate_managed_profile) = (
        _management_extension_functions())
    try:
        diagnostics = validate_managed_profile(body)
    except Exception as exc:  # noqa: BLE001 - validation stays a 400
        return {
            "ok": False,
            "diagnostics": [
                "extension profile validation failed: "
                + type(exc).__name__],
        }, 400
    if diagnostics:
        return {"ok": False, "diagnostics": list(diagnostics[:12])}, 400

    registry = _extensions_registry()
    boot_profile = (
        legacy_profile_seed(registry) if boot.get("authority") == "legacy"
        else profile_from_registry(registry))
    new_effective = profile_signature(body)
    application = (
        "unchanged" if new_effective == profile_signature(boot_profile)
        else "restart-required")
    path = boot.get("managed_path") or os.path.abspath(
        data_path("extension_profile.json"))
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        json_store.write_json(path, body)
    except OSError:
        return {
            "ok": False,
            "diagnostics": ["extension profile write failed"],
        }, 500
    except Exception:  # noqa: BLE001 - no partial write can remain
        return {
            "ok": False,
            "diagnostics": ["extension profile write failed"],
        }, 500
    try:
        management = _extension_management_state()
    except Exception as exc:  # noqa: BLE001 - the save already succeeded
        management = _extension_management_fallback(exc)
    return {
        "ok": True,
        "application": application,
        "management": management,
    }, 200



def _shadow_watcher_sample():
    """One filtered, fresh, read-only System0 state sample.

    Reuses the platform's existing read-only state path (``GetState`` through
    ``_system0_deps``); it never creates a motion run, subscribes to a device
    handle, writes a sentinel or sends an action.  Any missing/stale/erroring
    state returns ``None`` so the plugin reports unavailable instead of faking
    evidence.
    """
    try:
        selected = _system0_execution_id()
        if not selected:
            return None
        deps = _system0_deps(selected)
        get_state = deps.get("get_state") if isinstance(deps, dict) else None
        if not callable(get_state):
            return None
        state = get_state()
    except Exception:  # noqa: BLE001 - no real device / RPC failure = unavailable
        return None
    if not isinstance(state, dict) or state.get("error"):
        return None
    try:
        state_ts = int(state.get("timestamp_unix_ms") or 0)
    except (TypeError, ValueError):
        return None
    observed = int(time.time() * 1000)
    if state_ts <= 0 or observed - state_ts > 3000:
        return None
    run_id = _active.get("task_id") or None
    return {
        "schema": 1,
        "observed_at_ms": observed,
        "run_id": str(run_id) if run_id is not None else None,
        "source": "system0:state",
        "state": {
            "timestamp_unix_ms": state_ts,
            "backend": str(state.get("backend") or ""),
            "busy": bool(state.get("busy")),
            "left_joints": int(state.get("left_joints") or 0),
            "right_joints": int(state.get("right_joints") or 0),
            "left_pose": int(state.get("left_pose") or 0),
            "right_pose": int(state.get("right_pose") or 0),
        },
    }


def _shadow_watchers_service(registry=None):
    """Lazy singleton construction only; starting belongs to boot.

    The unified registry is the selection entry point.  With
    CEREBELLUM_EXTENSION_PROFILE set it is authoritative (legacy env ignored);
    otherwise the registry carries the unchanged legacy shadow profile.

    A stopped service is discarded only after its sampler thread has actually
    exited, so a later boot re-reads the profile.  A slow/stuck old sampler is
    retained, which makes ``start()`` refuse and prevents double sampling.
    Boot passes the registry it already built so selection is not rebuilt and
    telemetry statuses are not lost.
    """
    global _shadow_watchers
    with _shadow_watchers_lock:
        existing = _shadow_watchers
        if existing is not None:
            thread = getattr(existing, "_thread", None)
            alive = bool(thread is not None and thread.is_alive())
            stop = getattr(existing, "_stop", None)
            stopped = bool(stop is not None and stop.is_set())
            if alive or not stopped:
                return existing
            _shadow_watchers = None
    if registry is None:
        registry = _extensions_registry(refresh=True)
    profile = registry.shadow_profile()
    if not profile.enabled:
        return None
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    from plugins.shadow_watchers import ShadowWatcherService
    service = ShadowWatcherService(
        sample=_shadow_watcher_sample, profile=profile)
    with _shadow_watchers_lock:
        if _shadow_watchers is not None:
            return _shadow_watchers
        _shadow_watchers = service
        return service


def _stop_shadow_watchers() -> None:
    """Bounded stop; only drop the service after its sampler truly exited."""
    global _shadow_watchers
    service = _shadow_watchers
    if service is None:
        return
    service.stop(timeout_s=SHADOW_WATCHER_STOP_TIMEOUT_S)
    thread = getattr(service, "_thread", None)
    if thread is None or not thread.is_alive():
        with _shadow_watchers_lock:
            if _shadow_watchers is service:
                _shadow_watchers = None
        return
    print("[shadow-watchers] previous sampler still alive after bounded stop; "
          "retaining service to prevent double sampling", flush=True)


def _shadow_watchers_payload():
    """Read-only endpoint payload; never constructs, samples or raises."""
    service = _shadow_watchers
    if service is None:
        return {"ok": True, "plugins": []}
    if not service.started:
        payload = {"ok": True, "plugins": []}
        try:
            # A failed boot (bad profile) may still be worth diagnosing, but the
            # endpoint never turns that read into a sampler start.
            error = service.payload().get("profile_error")
        except Exception:  # noqa: BLE001 - diagnostics only
            error = None
        if error:
            payload["profile_error"] = error
        return payload
    try:
        return service.payload()
    except Exception as exc:  # noqa: BLE001 - diagnostics must not break the endpoint
        return {"ok": True, "plugins": [],
                "profile_error": f"shadow watcher unavailable: {type(exc).__name__}"}


def _sysmon_now_payload():
    payload = _sysmon_instance().now_payload()
    try:
        from domains.monitor_resources import snapshot
        payload["resources"] = snapshot(sys.modules[__name__], payload["latest"].get("obs"))
    except Exception as exc:  # noqa: BLE001 - leave host metrics available
        payload["resources_error"] = type(exc).__name__
    # 厂商系统监控（plugins/system_monitor）快照并进同一响应：一次请求看全
    # 「平台自采 + 厂商指标」。插件缺失/失败只少一个 key，不失败整个端点。
    try:
        payload["plugins"] = _plugins_registry().snapshots()
    except Exception:  # noqa: BLE001 - 插件通道绝不拖垮观测端点
        pass
    return payload


def _sysmon_rpc_payload():
    """RPC 明细现取（不落盘——高频全量按小时级时间序列保存不划算，实时排障
    现拉即可）：motion 服务端账（拦截器打点，采样于共享卷 json）+ 平台客户
    端账（metrics_rpc 进程内打点）。两端同链对照，差值即链路排队成本。"""
    motion = sysmon._read_motion_stats() or {}
    try:
        platform = metrics_rpc.REGISTRY.snapshot()
    except Exception:  # noqa: BLE001
        platform = {}
    from cerebellum_robot.rap_rpc_metrics import REGISTRY, TRAFFIC_WINDOW_S, WINDOW_S
    machines = _system0_machines_payload()["machines"]
    peers = {row["id"]: row["address"] for row in machines
             if row.get("address") and row.get("protocol_version") != "2"}
    return {
        "ok": True,
        "now_ms": int(time.time() * 1000),
        "motion": {
            "stale": motion.get("stale"),
            "age_ms": motion.get("age_ms"),
            "updated_ms": motion.get("updated_ms"),
            "rpc": motion.get("rpc") or {},
            "links": motion.get("links") or {},
            "link_age_s": motion.get("link_age_s") or {},
        },
        "platform": {"rpc": platform},
        "rap": {
            "window_s": WINDOW_S,
            "environments": {machine: REGISTRY.snapshot(peer) for machine, peer in peers.items()},
            "traffic_window_s": TRAFFIC_WINDOW_S,
            "traffic": {machine: REGISTRY.traffic_snapshot(peer) for machine, peer in peers.items()},
        },
    }


def _sysmon_series_payload(query):
    params = parse_qs(query or "")
    try:
        minutes = float(params.get("minutes", ["120"])[0])
    except (ValueError, IndexError):
        minutes = 120.0
    minutes = max(1.0, min(720.0, minutes))
    try:
        max_points = int(params.get("max_points", ["240"])[0])
    except (ValueError, IndexError):
        max_points = 240
    max_points = max(0, min(2000, max_points))
    return _sysmon_instance().series(minutes=minutes, max_points=max_points)

# 接管域已下沉 domains/takeover.py（2026-09 拆分）：交接哨兵与停稳等待、motion 回放控制、
# 回放轴发送器、接管会话入口与回放轴读数。历史下划线名原样再导入——server 侧调用点与测试
# （server._takeover_payload / server._takeover_pause_owner / server._platform_replay_follow 等）
# 零改动；被读的跨域状态与回放轴单例由子模块在调用时经 server 取。
from domains.takeover import (  # noqa: E402
    _takeover_replay_axis_sender_lock,
    _takeover_replay_axis_sender_stop_event,
    _takeover_replay_axis_sender_thread,
    _takeover_replay_axis_sender_value,
    _takeover_replay_axis_sender_at,
    _takeover_replay_axis_sender_source,
    _takeover_replay_keyboard_axis_at,
    _takeover_sentinels,
    _takeover_pickup_file,
    _takeover_pause_owner,
    _takeover_pause_for_handoff,
    _takeover_wait_for_motion_hold,
    _takeover_resume_after_handoff,
    _takeover_reset,
    _platform_replay_status,
    _platform_replay_follow,
    _platform_replay_control_start,
    _platform_replay_control_update,
    _platform_replay_control_stop,
    _takeover_replay_axis_sender_stop,
    _takeover_replay_axis_sender_update,
    _takeover_replay_axis_sender,
    _takeover_replay_axis_sender_start,
    _takeover_payload,
    _takeover_replay_axis_payload,
)

# 接管审计是每任务永久产物，不依赖“录制视频”开关：事件流记录谁/何时切换，
# 轨迹流记录接管期间从 motion GetState 读到的实际从臂反馈。10 Hz 对复盘足够，
# 又不会给 ROS/gRPC 状态链造成明显压力；可按部署环境覆盖。
try:
    _TAKEOVER_AUDIT_HZ = max(1.0, min(50.0, float(os.environ.get(
        "CEREBELLUM_TAKEOVER_AUDIT_HZ", "10"))))
except ValueError:
    _TAKEOVER_AUDIT_HZ = 10.0
_takeover_audit_lock = threading.Lock()
_takeover_recorders_lock = threading.Lock()
_takeover_recorders: dict[str, dict] = {}


# 接管审计域已下沉 domains/takeover_audit.py（2026-09 拆分）：审计事件落盘、轨迹采样
# 线程、轨迹终结摘要与审计汇总。历史下划线名原样再导入——server 侧调用点与测试
# （server._takeover_audit_event / server._takeover_audit_summary 等）零改动；被读的
# 模块级状态（_takeover_recorders / _TAKEOVER_AUDIT_HZ …）由子模块在调用时经 server 取。
from domains.takeover_audit import (  # noqa: E402
    _takeover_audit_event,
    _takeover_trajectory_write,
    _takeover_trajectory_start,
    _takeover_trajectory_stop,
    _takeover_audit_summary,
)

# 实体手柄接管键：默认监听右手柄摇杆按压键（/right_joystick/input 的
# joy_button）。只认 False→True 的按下沿，长按不会反复切换；环境变量可在
# 不改代码的情况下换到左右手柄的 sw1~sw4：
#   CEREBELLUM_TAKEOVER_BUTTON_TOPIC=/left_joystick/input
#   CEREBELLUM_TAKEOVER_BUTTON_FIELD=sw1
_HUMAN_STREAK_WINDOW_S = human_interaction.HUMAN_STREAK_WINDOW_S


def _takeover_env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return float(default)


_TAKEOVER_REPLAY_AXIS_FIELD = os.environ.get(
    "CEREBELLUM_TAKEOVER_REPLAY_AXIS_FIELD", "joystick_x").strip()
_TAKEOVER_REPLAY_AXIS_INVERT = os.environ.get(
    "CEREBELLUM_TAKEOVER_REPLAY_AXIS_INVERT", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }
_TAKEOVER_REPLAY_DEADZONE = max(0.05, min(0.95, _takeover_env_float(
    "CEREBELLUM_TAKEOVER_REPLAY_DEADZONE", 0.05)))
# Measured-trajectory replay is owned by platform/trajectory_replay.py.
# These constants belong to input routing and keyboard priority only.
_TAKEOVER_REPLAY_AXIS_TIMEOUT_S = max(0.10, min(1.0, _takeover_env_float(
    "CEREBELLUM_TAKEOVER_REPLAY_AXIS_TIMEOUT_S", 0.30)))
_TAKEOVER_REPLAY_KEYBOARD_LEASE_S = max(0.35, _TAKEOVER_REPLAY_AXIS_TIMEOUT_S + 0.05)
try:
    # 实体键防抖（判定键 SW1/SW2/SW3 + 接管键共用一条链）：机械触点抖动是毫秒
    # 级，0.1s 已绰绰有余；更高的默认值会让连击确认（confirm_n>1）与「双击
    # 切步」手感迟滞。要件变更只可经本 env 上抬。
    _TAKEOVER_BUTTON_DEBOUNCE_S = max(0.1, float(os.environ.get(
        "CEREBELLUM_TAKEOVER_BUTTON_DEBOUNCE_S", "0.1")))
except ValueError:
    _TAKEOVER_BUTTON_DEBOUNCE_S = 0.1


def _emit_system_event(kind, text, *, actor="operator", source="input",
                       level="info", **data):
    """统一系统事件流（run_events）的落点助手：平台侧「发生了一件事」都走它。

    落点是当前活动 run（没有 run 就静默丢弃——事件流是 run 级审计面）。记录失败
    绝不打断业务路径：本函数吞掉一切异常，只返回事件或 None。
    """
    try:
        task_id = _active.get("task_id") or _snapshot().get("active_task_id")
        return run_events.emit_event(
            task_id, kind=kind, text=text, actor=actor, source=source,
            level=level, data={key: value for key, value in data.items()
                               if value is not None} or None)
    except Exception:  # noqa: BLE001 - 审计面永不反噬业务
        return None


# Browser input dialogs have their own state and pause owner.  Keeping this
# outside the joystick callback makes the modal mapping authoritative for both
# mouse and hardware input.
_human_dialog_lock = threading.RLock()
_human_dialog = {
    "open": False,
    "kind": None,
    "task_id": None,
    "button_seq": 0,
    "button_action": None,
    "button_at": None,
}
_human_interaction_lock = threading.RLock()
# Serialize streak file transactions independently from the snapshot/state
# lock.  Keeping a distinct lock avoids lock inversion with _snapshot(), which
# already holds _state_lock before reading the interaction snapshot.
_human_streak_lock = threading.RLock()
_human_interaction_state = {
    "task_id": None,
    "target": "base",
    "step": None,
    "correction_episode": None,
    "action": None,
    "streak": 0,
    "need": 1,
    "streak_expires_at": None,
}


def _dialog_owner_file(task_id):
    return _sentinel_file("pause_owner", f"{task_id}_dialog")


def _manual_owner_file(task_id):
    return _sentinel_file("pause_owner", f"{task_id}_manual")


def _pause_has_owner(task_id):
    paths = (_dialog_owner_file(task_id), _manual_owner_file(task_id),
             _takeover_pause_owner(task_id))
    return any(os.path.exists(path) for path in paths)


def _pause_acquire_owner(task_id, owner):
    pause_file = _sentinel_file("pause", task_id)
    owner_file = _dialog_owner_file(task_id) if owner == "dialog" else _manual_owner_file(task_id)
    created_pause = not os.path.exists(pause_file)
    open(owner_file, "w").close()
    if created_pause:
        open(pause_file, "w").close()
    return created_pause


def _pause_release_owner(task_id, owner):
    owner_file = _dialog_owner_file(task_id) if owner == "dialog" else _manual_owner_file(task_id)
    try:
        os.remove(owner_file)
    except FileNotFoundError:
        pass
    if not _pause_has_owner(task_id):
        try:
            os.remove(_sentinel_file("pause", task_id))
        except FileNotFoundError:
            pass


def _human_interaction_snapshot(task_id):
    with _human_interaction_lock:
        state = dict(_human_interaction_state)
    if state.get("task_id") != task_id:
        return None
    expires = state.get("streak_expires_at")
    if expires is not None and time.time() >= float(expires):
        with _human_interaction_lock:
            _human_interaction_state.update({
                "action": None, "streak": 0, "streak_expires_at": None,
            })
            state = dict(_human_interaction_state)
    return state


# 【卡顿修复(2026-08 审计)】人工辅助哨兵是 /state 快照面的另一处热读：忙时
# 100ms 轮询每轮都 open+parse 一次哨兵 JSON，而哨兵绝大多数时刻根本不存在
# （纯 exists 检查即可短路）。两层缓存：
# - 负缓存：同一路径 0.5s 内刚确认不存在 → 连 stat 都跳过（读盘放大的大头
#   就是这每 100ms 一次的白测；真实落盘在人工点击之后，0.5s 内可见对
#   "弹失败原因框"这类信号无感）。
# - 正缓存：文件存在时按 (mtime_ns, size) 键控缓存解析结果——哨兵由
#   _record_human_streak 在 _human_streak_lock 内单写者覆写，新写入必然
#   换 mtime，同键即同物（模板同 vla_registry._VLA_BACKENDS_CACHE）。

_HUMAN_ASSIST_SENTINEL_CACHE = {
    "path": None,    # 最近一次探测的哨兵路径（按 task 隔离）
    "key": None,     # 命中时的 (mtime_ns, size)；None = 最近一次探测文件不存在
    "value": False,  # 命中时的 _pending_error_reason 结果
    "miss_at": 0.0,  # 最近一次确认"文件不存在"的时刻（负缓存计时起点）
}

# 观测 / 标定 / 读口域已下沉 server_obs.py（2026-09 拆分）：GetState 快照与三路抓帧、
# 手眼标定会话、grounding 冻结与校验、日志/邮件按偏移增量读。历史下划线名原样再导入
# ——server 侧调用点与测试（server._hand_eye_start / server._obs_payload 等）零改动；
# 被读的模块级工具与状态由子模块在调用时经 server 取（含 patch 语义）。
from server_obs import (  # noqa: E402
    _arm_dict,
    _stub,
    _preflight_robot_state,
    _state_payload,
    _capture_obs_payload,
    _observation_stream,
    _start_observation_stream,
    _frame_ring,
    _look_ring,
    _start_resident_look,
    _obs_payload,
    FrameRefError,
    _resolve_frame_ref,
    _hand_eye_rpc,
    _hand_eye_start,
    _hand_eye_status,
    _hand_eye_store,
    _hand_eye_cancel,
    _capture_grounding_payload,
    _save_grounding_payload,
    _grounding_payload,
    _read_from_offset,
    _offset_from_query,
    _logs_payload,
    _mail_payload,
    _watch_verdict,
)


# 启动/子进程支撑已下沉到 launch/ 包（2026-09 拆分第一步）：哨兵路径、终局归因纯判决、
# 子进程 env 组装、失败抽取、启动等待。历史下划线名原样再导入——server 侧调用点与
# patch 目标（server._sentinel_file 等）零改动；被读的模块级常量（_SENTINEL_TMP /
# EXAMPLES / STARTUP_TIMEOUT）仍留在本文件，子模块在调用时经 server 取。
from launch.runtime_support import (  # noqa: E402
    _await_startup,
    _classify_run_end,
    _extract_failure,
    _sentinel_file,
    _source_env,
)
from launch import motion_prewarm  # noqa: E402


def _pending_reason_state(task_id):
    """理由等待中的动作（"error" | "complete"）：判定连击达确认、理由尚未
    提交。assist 与 verdict 两个 drop 同看——/human-assist 的 pending 写前者、
    /verdict（人工 watcher 直接判）的 pending 写后者。前端据此被动开对应
    理由框——手柄按键没有 HTTP 响应回流，这是它唯一的开框信号。"""
    paths = (_sentinel_file("human_assist", task_id),
             _sentinel_file("verdict", task_id))
    cache = _HUMAN_ASSIST_SENTINEL_CACHE
    now = time.time()
    stats = []
    for path in paths:
        try:
            st = os.stat(path)
            stats.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stats.append(None)
    # 负缓存：两个哨兵都已确认不存在——0.5s 内不再碰文件系统。
    if (cache["path"] == paths and all(stat is None for stat in stats)
            and now - cache["miss_at"] < 0.5):
        return None
    if cache["path"] == paths and cache["key"] == tuple(stats):
        return cache["value"]
    value = None
    for path in paths:
        drop = json_store.read_dict(path)
        if (isinstance(drop, dict) and drop.get("confirmed")
                and drop.get("pending_reason")):
            action = str(drop.get("action") or "")
            if action in ("error", "complete"):
                value = action
                break
    cache.update(path=paths, key=tuple(stats), value=value, miss_at=now)
    return value


def _pending_error_reason(task_id):
    """（名称沿用旧单语义）是否有任何理由弹窗开着——完成/失败任一方的
    pending 都算；具体哪类用 _pending_reason_state。"""
    return _pending_reason_state(task_id) is not None


def _human_interaction_view(busy, task_id):
    interaction = _human_interaction_snapshot(task_id) if busy and task_id else None
    pending = _pending_reason_state(task_id) if (busy and task_id) else None
    if pending:
        if interaction is None:
            interaction = {}
        interaction["pending_reason"] = True
        interaction["action"] = pending
    return interaction


def _set_human_interaction_state(task_id, *, target="base", step=None,
                                 correction_episode=None, action=None,
                                 streak=0, need=1, expires_at=None):
    with _human_interaction_lock:
        _human_interaction_state.update({
            "task_id": task_id,
            "target": str(target or "base"),
            "step": step,
            "correction_episode": correction_episode,
            "action": action,
            "streak": max(0, int(streak or 0)),
            "need": max(1, int(need or 1)),
            "streak_expires_at": expires_at,
        })


def _shutdown_payload(reason: str):
    """Graceful service shutdown (关闭服务): SafeStop first, then ask the motion
    service to exit, then exit this platform server. The container's restart
    policy (on-failure) keeps a clean exit down — start it again from the host."""
    # 关闭服务必须同步等软停落地：紧接着运动服务就退出，加固不能再等后台。
    safe_stop = _stop_payload(reason or "web console shutdown", wait_safe_stop=True)
    try:
        stub, timeout = _stub()
        stub.Shutdown(ShutdownRequest(reason=reason or "web console shutdown"), timeout=timeout)
    except Exception as exc:
        # The motion service may already be gone — shutting down anyway.
        print(f"shutdown: motion Shutdown RPC failed ({type(exc).__name__}: {exc}); exiting anyway", flush=True)
    threading.Timer(0.5, os._exit, args=(0,)).start()
    return {"ok": True, "shutting_down": True, "safe_stop": safe_stop}, 200


# 归零 RPC 撞上「另一条运动在跑」时的有限重试：刚终止 / 刚退出接管时动作锁
# 可能还在收尾，一次就放弃等于把操作员的点击丢掉（现象：点了归零没反应）。
_HOME_BUSY_MARKERS = ("another motion operation is active", "controllerbusy")


def _is_motion_busy_error(error) -> bool:
    text = str(error or "").lower()
    return any(marker in text for marker in _HOME_BUSY_MARKERS)


def _run_took_over(scheduled_task_id: str) -> bool:
    """归零被调度之后，是否有**别的** run 接管了（= 本次归零该让路）。

    注意与「平台是否空闲」区分：任务结束的自动归零是在 run 线程 finally 里、
    _run_lock 释放之前拉起的（run_launch._auto_home_on_run_end），那一刻用它自己
    的锁判忙必然为真——2026-09-11 的回归就是这么把自动归零全掐掉的。
    空闲（active=None）与「还是自己这个 run 在收尾」都不算接管。
    """
    with _state_lock:
        active = _active.get("task_id")
    return bool(active) and str(active) != str(scheduled_task_id)


def _declared_home_rows(profile: dict) -> list[dict]:
    """Per-arm native return_home rows declared by the selected Describe."""
    return sorted(_native_home_rows((profile or {}).get("descriptor")),
                  key=lambda row: str(row.get("instance_id") or ""))


def _registered_home_target(machine_id: str) -> tuple[dict | None, dict | None, int]:
    """Resolve one explicit machine from the existing RAP provider registry.

    Selection never changes: the returned profile/connection are captured now
    and passed to the background home body.  There is no endpoint input.
    """
    target_id = str(machine_id or "").strip()
    if not target_id:
        return None, {"ok": False, "code": "invalid_machine_id",
                      "error": "machine_id 不能为空"}, 400
    registry = SYSTEM0_REGISTRY
    connection = (getattr(registry, "connections", {}) or {}).get(target_id)
    if connection is None:
        return None, {"ok": False, "code": "unknown_machine_id",
                      "error": f"未注册的 RAP machine_id：{target_id}"}, 404
    import copy
    connection = copy.deepcopy(connection)
    try:
        profile = registry.probe(connection)
    except Exception as exc:  # noqa: BLE001 - discovery failure is a clean reject
        return None, {"ok": False, "code": "machine_discovery_failed",
                      "error": f"{target_id} Describe 失败：{type(exc).__name__}: {exc}"}, 409
    profile = copy.deepcopy(profile)
    rows = _declared_home_rows(profile)
    import joint_home
    if not profile.get("joint_zero_available") or not (rows or joint_home.rows(profile.get('descriptor') or {})):
        return None, {"ok": False, "code": "joint_zero_unsupported",
                      "error": f"{target_id} 未声明可执行的 return_home 能力；未发送任何动作"}, 409
    return {"machine_id": target_id, "profile": profile,
            "connection": connection, "rows": rows}, None, 200


def _declared_home_duration(row: dict,
                            override: float | None = None) -> tuple[float | None, str]:
    """Resolve a requested or saved duration; otherwise defer to RAP's schema.

    The value is validated against the declared schema and never clipped or
    defaulted here.  ``override`` is the request ``duration_s`` for an explicit
    machine target; it is not inherited from the platform's 1–4s Desktop knob.
    """
    screen = ((row.get("definition") or {}).get("input") or {})
    properties = screen.get("properties") or {}
    if "duration_s" not in properties:
        if override is not None:
            return None, "该 home schema 未声明 duration_s，拒绝附加未知字段"
        return None, ""
    raw = override if override is not None else _settings_snapshot().get("home_duration_s")
    if raw in (None, ""):
        if "duration_s" in (screen.get("required") or ()):
            return None, "home 能力要求 duration_s，但未提供 duration_s/home_duration_s"
        return None, ""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None, "duration_s 必须是数字"
    if not math.isfinite(value):
        return None, "duration_s 必须是有限数字"
    spec = properties.get("duration_s") or {}
    exclusive = spec.get("exclusiveMinimum")
    if isinstance(exclusive, (int, float)) and not isinstance(exclusive, bool):
        if value <= float(exclusive):
            return None, f"duration_s 必须大于 {exclusive}"
    minimum = spec.get("minimum")
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
        if value < float(minimum):
            return None, f"duration_s 不能小于 {minimum}"
    maximum = spec.get("maximum")
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
        if value > float(maximum):
            return None, f"duration_s 不能大于 {maximum}"
    return value, ""


def _declared_home_serial(task_id: str, selected: str, rows: list[dict],
                          *, duration_override: float | None = None,
                          machine_id: str | None = None, operation_pin=None, _groups=None) -> dict:
    """Dispatch validated home groups through the existing single-owner gateway.

    Independent declarations keep one arm per Write. The caller may supply a
    complete explicitly synchronous group; all members then share one native
    operation/result. Unknown outcomes are never split or retried.
    """
    from domains import action_ops
    from domains import rap as rap_domain

    durations = {}
    for row in rows:
        instance = str(row.get("instance_id") or "")
        duration_s, duration_error = _declared_home_duration(row, duration_override)
        if duration_error:
            return {"ok": False, "error": f"{instance}: {duration_error}",
                    "mode": "declared_per_arm_return_home", "arms": []}
        durations[instance] = duration_s
    try:
        attempts = max(1, int(float(
            os.environ.get("CEREBELLUM_HOME_BUSY_RETRIES", "25"))))
    except (TypeError, ValueError):
        attempts = 25
    groups = _groups or [[row] for row in rows]
    synchronized = any(len(group) > 1 for group in groups)
    arms = []
    error_parts = []
    for index, group in enumerate(groups):
        instances = [str(row.get("instance_id") or "") for row in group]
        request_id = f"platform-home-{task_id}-{'-'.join(instances)}"
        targets = []
        for row, instance in zip(group, instances):
            action = {} if durations[instance] is None else {"duration_s": durations[instance]}
            schema = ((row.get('definition') or {}).get('input') or {}).get('properties') or {}
            gripper = schema.get('gripper_position') or {}
            semantics = {**((row.get('definition') or {}).get('semantics') or {}),
                         **(row.get('parameters') or {})}
            if (gripper.get('minimum') == 0 and gripper.get('maximum') == 1
                    and semantics.get('gripper_position_convention') == 'normalized_opening_0_closed_1_open'):
                action['gripper_position'] = 0.0
            targets.append({'instance_id': instance, 'capability': 'return_home', 'action': action})
        result, code, uncertain = {}, 502, False
        for attempt in range(attempts):
            try:
                # Process-local identity only; never sourced from request JSON.
                with action_ops._declared_home_owner(task_id):
                    result, code = rap_domain.control_rap_operation(
                        "call",
                        {"targets": targets,
                         "runtime": machine_id or selected, "request_id": request_id,
                         "confirm": True},
                        confirm=True,
                        **({"_operation_pin": operation_pin}
                           if operation_pin is not None else {}),
                    )
            except Exception as exc:  # noqa: BLE001 - uncertainty stops the sequence
                result, code, uncertain = (
                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 502, True)
                break
            if not isinstance(result, dict):
                result, code = {"ok": False, "error": str(result)}, code
            # Only clean pre-dispatch busy failures use the legacy short window;
            # this is not a retry after a possible dispatch.
            if (code == 409 and result.get("code") in {"run_busy", "control_busy"}
                    and result.get("dispatched") is not True
                    and result.get("executed") is not True
                    and attempt + 1 < attempts):
                time.sleep(0.08)
                continue
            break
        ok = code < 400 and result.get("ok") is True
        source_changed = result.get("code") in {"runtime_identity_changed", "binding_changed"}
        if not ok:
            error_parts.append(f"{', '.join(instances)}: {result.get('error') or 'failed'}")
            uncertain = uncertain or result.get("outcome") in {"unknown", "terminal_unknown"}
            uncertain = uncertain or result.get("code") == "motion_cancelled"
            uncertain = uncertain or str(result.get("status") or "").lower() == "cancelled"
            uncertain = uncertain or (result.get("dispatched") is True
                                      and result.get("executed") is None)
        arms.extend({"instance_id": instance, "ok": ok, "status": code,
                     "request_id": result.get("request_id") or request_id,
                     "result": result} for instance in instances)
        if uncertain or source_changed:
            for remaining in [row for rest in groups[index + 1:] for row in rest]:
                skipped_instance = str(remaining.get("instance_id") or "")
                arms.append({"instance_id": skipped_instance, "ok": False,
                             "skipped": True, "status": None,
                             "request_id": None, "result": None,
                             "reason": ("execution source changed; not dispatched" if source_changed
                                        else "previous arm outcome unknown; not dispatched")})
            break
    completed = [arm["instance_id"] for arm in arms if arm["ok"]]
    failed = [arm["instance_id"] for arm in arms
              if not arm["ok"] and not arm.get("skipped")]
    skipped = [arm["instance_id"] for arm in arms if arm.get("skipped")]
    error_parts += [f"{arm['instance_id']}: skipped after uncertain outcome"
                    for arm in arms if arm.get("skipped")]
    return {
        "ok": not failed and not skipped,
        "partial": bool(completed and (failed or skipped)),
        "error": "；".join(error_parts),
        "request_id": f"platform-home-{task_id}",
        "mode": ("declared_synchronized_return_home" if synchronized
                 else "declared_per_arm_return_home"),
        "machine_id": machine_id or selected,
        "completed_arms": completed,
        "failed_arms": failed,
        "skipped_arms": skipped,
        "arms": arms,
    }


def _declared_home(task_id, selected, rows, **kwargs):
    """Batch only the group explicitly declared synchronous by every member."""
    instances = {str(row.get('instance_id') or '') for row in rows}
    synchronized = len(instances) > 1
    for row in rows:
        semantics = {**((row.get('definition') or {}).get('semantics') or {}),
                     **(row.get('parameters') or {})}
        groups = semantics.get('target_groups') or []
        required = semantics.get('required_instances')
        required_group = isinstance(required, (list, tuple)) and set(required) == instances
        synchronous_group = semantics.get('synchronous_targets') is True and any(
            isinstance(group, (list, tuple)) and set(group) == instances for group in groups)
        synchronized = synchronized and (required_group or synchronous_group)
    if synchronized:
        durations = [_declared_home_duration(row, kwargs.get('duration_override'))[0] for row in rows]
        if len(set(durations)) != 1:
            return {'ok': False, 'error': 'synchronized home requires the same duration_s', 'arms': []}
    return _declared_home_serial(task_id, selected, rows,
        _groups=[rows] if synchronized else None, **kwargs)


def _motion_return_home(task_id: str,
                        abandon_on_new_run: bool = False,
                        system0_id: str | None = None,
                        target: dict | None = None,
                        duration_s: float | None = None, execution_source=None) -> dict:
    """Execute the native home group declared by the selected RAP runtime.

    Exactly one native ``ReturnHome`` RPC, like main: the runtime owns the whole
    home trajectory, including the gripper micro-open/close on Desktop.  The
    platform only supplies ``duration_s`` when the selected runtime's home action
    schema declares it (Desktop four-arm home); the main-line arm-home contract
    has no duration field and stays untouched.

    Runtimes that declare independent per-arm ``return_home`` actions (and no
    legacy ``ReturnHome`` RPC) use one batch only when every member declares
    the complete synchronous group. Other devices retain their independent
    operations through the same single-owner RAP gateway.
    """
    if execution_source is not None:
        if execution_source.task_id != task_id:
            return {"ok": False, "code": "target_mismatch",
                    "error": "回位源不属于本任务；未发送动作", "arms": []}
        profile = execution_source.profile_copy()
        rows = _declared_home_rows(profile)
        if not rows:
            import joint_home
            if joint_home.rows(profile.get('descriptor') or {}):
                return joint_home.execute(sys.modules[__name__], task_id, execution_source, duration_s)
            return {"ok": False, "code": "home_unsupported",
                    "error": "执行源未声明 return_home；未发送动作", "arms": []}
        return _declared_home(
            task_id, execution_source.machine_id, rows,
            duration_override=duration_s if _home_duration_available(profile.get("descriptor")) else None,
            machine_id=execution_source.machine_id, operation_pin=execution_source.operation_record())
    if target is not None:
        selected = str(target.get("machine_id") or "").strip()
        profile = target.get("profile") or {}
        rows = list(target.get("rows") or _declared_home_rows(profile))
        import joint_home
        if not selected or not (rows or joint_home.rows(profile.get('descriptor') or {})):
            return {"ok": False,
                    "error": "explicit machine target has no declared per-arm return_home",
                    "machine_id": selected or None,
                    "mode": "declared_per_arm_return_home", "arms": []}
        from data_sources.run_source import RunSource
        source = RunSource.capture(
            task_id=task_id, machine_id=selected,
            motion_addr=(target.get("connection") or {}).get("motion_addr"),
            media_stream_base="", profile=profile)
        if not rows:
            return joint_home.execute(sys.modules[__name__], task_id, source, duration_s)
        return _declared_home(
            task_id, selected, rows,
            duration_override=duration_s, machine_id=selected,
            operation_pin=source.operation_record())
    if not _system0_capability("joint_zero_available", system0_id):
        return {"ok": False, "error": "selected System0 does not support ReturnHome"}
    selected = str(system0_id or "").strip() or _system0_execution_id()
    profile = SYSTEM0_BY_ID.get(selected) or {}
    interfaces = set(((profile.get("descriptor") or {}).get("interfaces") or []))
    rows = _declared_home_rows(profile)
    import joint_home
    if not rows and joint_home.rows(profile.get('descriptor') or {}):
        from data_sources.run_source import RunSource
        source = RunSource.capture(task_id=task_id, machine_id=selected,
            motion_addr=_system0_motion_addr(selected), media_stream_base='', profile=profile)
        return joint_home.execute(sys.modules[__name__], task_id, source, duration_s)
    if "ReturnHome" not in interfaces and (interfaces or rows):
        if rows:
            override = duration_s if _home_duration_available(profile.get("descriptor")) else None
            return _declared_home(
                task_id, selected, rows, **({"duration_override": override} if override is not None else {}))
        return {"ok": False, "code": "home_unsupported",
                "error": "所选设备未声明 return_home；不以全零关节目标替代 Home"}
    timeout = 70.0
    native_duration = 0.0
    if _system0_home_duration_available(selected):
        try:
            value = duration_s if duration_s is not None else _settings_snapshot().get("home_duration_s")
            native_duration = float(value or 2.0)
        except (TypeError, ValueError):
            native_duration = 2.0
        native_duration = max(1.0, min(4.0, native_duration))
    stub = motion_client.stub(_system0_motion_addr(system0_id))
    request = ReturnHomeRequest(
        request_id=f"platform-home-{task_id}",
        duration_s=native_duration,
    )
    try:
        attempts = max(1, int(float(
            os.environ.get("CEREBELLUM_HOME_BUSY_RETRIES", "25"))))
    except (TypeError, ValueError):
        attempts = 25
    last_error = ""
    for attempt in range(attempts):
        # 新任务已经**接管**（不是「还有 run 在收尾」）→ 放弃本次自动归零。
        # 2026-09-11 事故：判据一度写成 _launch_idle_s() == 0，而归零线程是在
        # run 线程 finally 里、_run_lock 释放**之前**拉起的（run_launch 里
        # _auto_home_on_run_end 在 release 前 4 行）——于是每次自动归零都判成
        # 「新任务接管」，关节归零再也不触发。正确判据 = 活动 run 的 task_id
        # 是否已经不是本次调度者（空闲 = None = 照常归零）。
        if abandon_on_new_run and _run_took_over(task_id):
            return {"ok": False,
                    "error": "a new run took over; auto-home aborted",
                    "request_id": request.request_id}
        try:
            response = stub.ReturnHome(request, timeout=timeout)
            return {
                "ok": bool(response.ok),
                "error": response.error,
                "request_id": response.request_id,
            }
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if not _is_motion_busy_error(last_error) or attempt == attempts - 1:
                raise
            time.sleep(0.08)  # 20×0.08s ≈ 1.6s 的等待窗口
    return {"ok": False, "error": last_error}


_rap_teleop = None
_rap_teleop_paused = False
_teleop_control = None


def _rap_teleop_pause(paused):
    from cerebellum_robot.rap_control import Teleoperation
    global _rap_teleop, _rap_teleop_paused
    with _teleop_lock:
        if _rap_teleop is None or _rap_teleop_paused == paused:
            return
        if paused:
            _rap_teleop.stop()
        else:
            session = Teleoperation(_rap_teleop.config)
            _rap_teleop = session
            try:
                if _teleop_control is not None:
                    _teleop_control.bind(session)
                session.start()  # Rebase at current poses; never replay paused input.
            except Exception as exc:
                session.error = str(exc)
                session.stop()
                raise
        _rap_teleop_paused = paused


def _rap_teleop_status():
    session = _rap_teleop
    config = getattr(session, "config", None)
    config = config if isinstance(config, dict) else {}
    state_age_s = None
    if session is not None:
        received = getattr(session, "received", None) or {}
        if received:
            try:
                state_age_s = round(max(time.monotonic() - stamp
                                         for stamp in received.values()), 2)
            except (TypeError, ValueError):
                state_age_s = None
    # error 现在是可诊断文案（哪一侧断流/多久/对端地址）；stale_timeout_s 与
    # state_age_s 让前端/现场能直接看出「阈值多少、此刻状态已经多旧」。
    return {"ok": not session or not session.error,
            "active": bool(session and not session.done.is_set()),
            "paused": _rap_teleop_paused,
            "error": session.error if session else "",
            "action_id": session.action.action_id if session and session.action else "",
            "stale_timeout_s": getattr(session, "stale_timeout_s", None),
            "path": ("native" if config.get("mode") == "native_teleop" else "platform") if session else None,
            "mapping_mode": config.get("mode"),
            "state_age_s": state_age_s}


def _motion_providers():
    """plugins.motion_providers：可信动作/遥操 provider 的候选与解析。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    from plugins import motion_providers
    return motion_providers


def _extensions_registry_or_none():
    """统一 extension registry；旧宿主缺入口时返回 None（=没有选择）。

    只把「宿主没有这个入口」（AttributeError）当作未接通。registry 构建失败
    必须向上抛出并由遥操入口拒绝启动：不能把坏 profile 坍缩成「没有选择」再
    回落内置映射。注册动作/遥操 provider 必须经由这个 registry。
    """
    try:
        return _extensions_registry()
    except AttributeError:
        return None


def _apply_teleop_mapping(config, *, platform_only: bool):
    """让选中的可信遥操 provider 适配宿主已生成的映射（只放行安全键）。

    provider 拿到宿主 ``_rap_control_plan()`` 的**副本**（含 platform_only
    调整后的 guiding=[]），返回白名单键的小覆盖：反向夹爪、夹爪映射开关
    （宿主只会接受「再关」、不会接受「开回」）、夹爪量程（逐边界被夹回
    宿主从设备描述推导的量程内）。设备地址、输入/输出臂、guiding、角色、
    节拍与 step_limits 不可改——provider 碰这些键即拒绝启动。宿主仍负责
    创建 Teleoperation、取得网关所有权、stop/cleanup；provider 不接触
    会话/网关/凭据。默认（未选择 provider）原样返回，RAP mapping /
    platform_only 行为不变；多个已启用或 provider 失败 → fail closed。
    """
    try:
        module = _motion_providers()
        spec, provider, selected = module.resolve(
            _extensions_registry_or_none(), "teleop")
        if not selected:
            return config
        # 深拷贝：plan 的 config 含 guiding/arm ids/step_limits/量程等嵌套容器，
        # provider 原地改写不得穿透到宿主将要交给 Teleoperation 的那一份。
        overrides = module.invoke_provider(
            spec, provider, "teleop", copy.deepcopy(config),
            platform_only=platform_only)
    except Exception as exc:
        if isinstance(exc, RuntimeError) and str(exc).startswith("遥操映射 provider"):
            raise
        raise RuntimeError(
            "遥操映射 provider 不可用，拒绝启动："
            f"{type(exc).__name__}: {exc}") from exc

    def _fail(message):
        raise RuntimeError(f"遥操映射 provider {spec.id} 返回不合法：{message}")

    effective = dict(config)
    if "reverse_gripper" in overrides:
        value = overrides["reverse_gripper"]
        if not isinstance(value, bool):
            _fail("reverse_gripper 必须是布尔值")
        effective["reverse_gripper"] = value
    if "grippers" in overrides:
        host = list(config.get("grippers") or [])
        value = overrides["grippers"]
        if (not isinstance(value, (list, tuple)) or len(value) != len(host)
                or not all(isinstance(item, bool) for item in value)):
            _fail("grippers 必须是与臂数等长的布尔数组")
        # 只允许关、不允许开：宿主判定的夹爪可写性不能被 provider 恢复。
        effective["grippers"] = [bool(host[i]) and bool(value[i])
                                for i in range(len(host))]
    for key in ("gripper_ranges", "gripper_source_ranges"):
        if key not in overrides:
            continue
        host = list(config.get(key) or [])
        value = overrides[key]
        if not isinstance(value, (list, tuple)) or len(value) != len(host):
            _fail(f"{key} 必须是与臂数等长的 [low, high] 数组")
        clamped = []
        for override, limits in zip(value, host):
            try:
                if (not isinstance(override, (list, tuple)) or len(override) != 2
                        or not all(isinstance(bound, (int, float))
                                   and not isinstance(bound, bool)
                                   and math.isfinite(bound) for bound in override)):
                    _fail(f"{key} 的每一项必须是 [low, high] 数字对")
                # 收窄只许收窄：越界边界被夹回宿主推导的设备量程内。
                low = max(float(override[0]), float(limits[0]))
                high = min(float(override[1]), float(limits[1]))
            except (TypeError, ValueError, OverflowError):
                _fail(f"{key} 的每一项必须是有限的 [low, high] 数字对")
            if not low < high:
                _fail(f"{key} 收窄后为空区间")
            clamped.append([low, high])
        effective[key] = clamped
    return effective


def _teleop_start(task_id: str, takeover: bool = False, *, platform_only: bool = False,
                  execution_source=None) -> dict:
    from cerebellum_robot.rap_control import Teleoperation
    global _rap_teleop, _rap_teleop_paused, _teleop_control
    with _teleop_lock:
        if _rap_teleop is not None:
            raise RuntimeError("请先结束当前遥操作会话")
        plan_options = {"prefer_native": False} if platform_only else {}
        if execution_source is not None:
            plan_options["execution_source"] = execution_source
        config = _rap_control_plan(**plan_options)
        if platform_only:
            # 平台遥操测试不依赖主端厂商 hand-guiding；适配器自己驱动从端。
            config["guiding"] = []
        mapped = _apply_teleop_mapping(config, platform_only=platform_only)
        if config.get("mode") == "native_teleop" and any(
                mapped.get(key) != config.get(key) for key in (
                    "reverse_gripper", "grippers", "gripper_ranges", "gripper_source_ranges")):
            # A native bridge cannot apply a platform provider's mapping.
            mapped["mode"] = config["platform_mode"]
            mapped["adapter"] = config["platform_adapter"]
        config = mapped
        session = Teleoperation(config)
        _rap_teleop = session
        if _command_service is not None:
            from execution.teleop import TeleopControl
            _teleop_control = TeleopControl(_command_service.gateway,
                _command_service.task_owner(task_id) if takeover else None,
                command_service=_command_service)
        with _state_lock:
            _teleop_state.update(active=True, task_id=task_id, started_at=time.time())
        try:
            if _teleop_control is not None:
                _teleop_control.bind(session)
            session.start()
        except Exception as exc:
            session.error = str(exc)
            session.stop()  # If cleanup fails, retain ownership and block model motion.
            if _teleop_control is not None:
                _teleop_control.close()
                _teleop_control = None
            _rap_teleop = None
            with _state_lock:
                _teleop_state.update(active=False, task_id=None, started_at=None)
            raise
        _rap_teleop_paused = False
    return _rap_teleop_status()


def _teleop_stop(reason: str, task_id=None, *, retry_release=False,
                 retry_when_finished=False, expected_session=None) -> bool:
    global _rap_teleop, _rap_teleop_paused, _teleop_control
    with _teleop_lock:
        if expected_session is not None and _rap_teleop is not expected_session:
            return False
        with _state_lock:
            if not _teleop_state["active"]:
                return False
            owner_task_id = _teleop_state.get("task_id")
            if task_id is not None and owner_task_id != task_id:
                return False
        attempts = 2 if retry_release else 1
        for attempt in range(attempts):
            try:
                if _rap_teleop is not None:
                    started_ns = perf_timeline.now_ns()
                    try:
                        _rap_teleop.stop()
                    finally:
                        perf_timeline.record("teleop.session_stop", run_id=owner_task_id,
                                             start_ns=started_ns, attempt=attempt + 1)
                if _teleop_control is not None:
                    started_ns = perf_timeline.now_ns()
                    try:
                        _teleop_control.close()
                    finally:
                        perf_timeline.record("teleop.return_control", run_id=owner_task_id,
                                             start_ns=started_ns, attempt=attempt + 1)
                    _teleop_control = None
                break
            except Exception as exc:
                print(f"[teleop] RAP cleanup failed: {exc}", flush=True)
                if attempt + 1 < attempts:
                    # The native stop and its idle status can arrive after the first release attempt.
                    time.sleep(0.25)
        else:
            if retry_when_finished and _rap_teleop is not None:
                threading.Thread(target=_retry_finished_teleop,
                                 args=(reason, owner_task_id, _rap_teleop),
                                 daemon=True, name="teleop-release").start()
            return False  # Keep ownership until the action has actually terminated.
        _rap_teleop = None
        _rap_teleop_paused = False
        with _state_lock:
            _teleop_state.update(active=False, task_id=None, started_at=None)
        return True


def _retry_finished_teleop(reason, task_id, session):
    """Retry release for the ended task and its original session only."""
    for delay in (1, 2, 4, 8, 15, 30):
        time.sleep(delay)
        with _state_lock:
            if not _teleop_state["active"] or _teleop_state.get("task_id") != task_id:
                return
        if _rap_teleop is not session:
            return
        if _teleop_stop(reason, task_id=task_id, expected_session=session):
            print(f"[teleop] confirmed delayed release for {task_id}", flush=True)
            return


# —— 遥操测试（独立会话：不开 run，直接起停厂商遥操 + 诊断录制）————————
# 2026-09-16 用户反馈：快速转抓夹关节很卡、快速前移/后退不跟手，需要逐拍数据
# 复盘（主臂位姿/从臂指令/从臂关节电流/逐跳时延）。motion 侧 teleop_diag.py 在
# 每次遥操会话（测试/人工 run/接管）被动旁听 ROS 话题落 JSONL；平台侧这里只做
# 会话启停代理 + 诊断文件读口。测试会话 = _teleop_state 的 owner 记
# "teleop-test"——被 run 抢走时 owner 覆写，状态自然显示已结束。
_TELEOP_TEST_TASK_ID = "teleop-test"


def _teleop_test_payload() -> dict:
    """测试会话状态（从 _teleop_state 派生，不自持状态）。"""
    with _state_lock:
        active = bool(_teleop_state.get("active"))
        owner = _teleop_state.get("task_id")
        started_at = _teleop_state.get("started_at")
    session_status = _rap_teleop_status()
    test_active = bool(active and (owner == _TELEOP_TEST_TASK_ID or not _active.get("task_id")))
    # Diagnostic files belong to the Adapter host. Never inspect a Client-local
    # directory that may contain a different robot's stale recording.
    status, code = _system0_runtime_status()
    diagnostics = status.get("teleop_diagnostics") if code == 200 else None
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    payload: dict = {
        "ok": True, "active": test_active, "error": session_status["error"],
        "mapping": {key: value for key, value in _rap_teleop.config.items()
                    if key != "expected_sources"} if _rap_teleop else None,
        "superseded": bool(active and owner != _TELEOP_TEST_TASK_ID and _active.get("task_id")),
        "teleop_owner": owner if active else None,
        "started_at": started_at if test_active else None,
        "duration_ms": int((time.time() - started_at) * 1000) if test_active else 0,
        "diagnostics_available": bool(diagnostics.get("available")),
        "recording": bool(test_active and diagnostics.get("recording")),
        "file": diagnostics.get("file"),
        "latest_t_ms": diagnostics.get("latest_t_ms"),
        "summary": diagnostics.get("summary"),
        "diagnostics_error": diagnostics.get("error") or (
            "当前 Adapter 未提供逐拍诊断" if not diagnostics.get("available") else None),
    }
    return payload


def _teleop_test_start(req: dict):
    if not _run_lock.acquire(blocking=False):
        return {"ok": False, "error": "busy: a task or System0 switch is active"}, 409
    try:
        profile = SYSTEM0_BY_ID.get(_system0_execution_id(), {})
        if profile.get("discovery_error"):
            return {"ok": False, "error": profile["discovery_error"]}, 400
        # 平台遥操由能力驱动（rap_control.plan），不以厂商 teleop_available 为门。
        try:
            _rap_control_plan()
        except Exception as exc:
            return {"ok": False, "error": f"当前主从组合不满足平台遥操能力：{exc}"}, 400
        return _teleop_test_start_unlocked(req)
    finally:
        _run_lock.release()


def _teleop_test_start_unlocked(req: dict) -> "tuple[dict, int]":
    """开一次遥操测试：不开 run，直接拉起厂商遥操（同人工 run 的纯遥操语义）。
    诊断录制由 motion 侧在 Teleoperation(1) 成功后自动开（teleop_diag.py）。"""
    if _active.get("instruction"):
        return ({"ok": False,
                 "error": "有任务在跑或刚收尾——遥操测试只能在平台空闲时开始"},
                409)
    with _state_lock:
        if _teleop_state.get("active"):
            owner = _teleop_state.get("task_id")
            who = "遥操测试已在进行" if owner == _TELEOP_TEST_TASK_ID \
                else "遥操会话已被任务占用（先结束该任务）"
            return {"ok": False, "error": who}, 409
    try:
        _teleop_start(_TELEOP_TEST_TASK_ID, takeover=False, platform_only=True)
    except Exception as exc:
        return {"ok": False,
                "error": f"motion 拒绝开始遥操: {type(exc).__name__}: {exc}"}, 502
    return _teleop_test_payload(), 200


def _teleop_test_stop(req: dict) -> "tuple[dict, int]":
    """结束遥操测试：停厂商遥操（owner 校验——被 run 抢走时不误停 run 的
    会话），读回诊断摘要（每通道样本数/频率、时长、文件）。"""
    reason = str((req or {}).get("reason") or "teleop test stopped from web")
    with _state_lock:
        owner = _teleop_state.get("task_id") if _teleop_state.get("active") else None
    if owner is None:
        return {"ok": False, "error": "没有进行中的遥操测试"}, 409
    if owner != _TELEOP_TEST_TASK_ID and _active.get("task_id"):
        return {"ok": False,
                "error": f"遥操会话已被 {owner} 接管，测试会话已随之结束"}, 409
    try:
        stopped = _teleop_stop(reason, task_id=owner)
    except Exception as exc:
        return {"ok": False,
                "error": f"motion 停遥操失败: {type(exc).__name__}: {exc}"}, 502
    payload = _teleop_test_payload()
    payload["stopped"] = bool(stopped)
    return payload, 200


def _teleop_test_status() -> "tuple[dict, int]":
    """测试会话状态（前端 1s 轮询）：active/时长/录制文件/最新样本时刻，
    或结束后的完整摘要。"""
    return _teleop_test_payload(), 200


_AUTO_HOME_TRIGGER_DEFAULTS = ("complete", "error", "terminate")


def _auto_home_outcome(task_id: str) -> str | None:
    """Classify the terminal cause without changing runtime state.

    Watcher verdict (watcher_stop tail state) is authoritative when present;
    a non-empty terminate sentinel only classifies runs that never got a
    verdict (operator kill, watchdog teardown).  Empty sentinels are used
    internally by watcher/reaper paths and never count as terminate.
    """
    verdict = _watch_verdict(task_id)
    body = None
    stop_file = _sentinel_file("stop", task_id)
    try:
        if os.path.exists(stop_file):
            with open(stop_file, "r", encoding="utf-8", errors="replace") as fh:
                body = fh.read()
    except OSError:
        pass
    return _classify_run_end(verdict, body)


def _auto_home_on_run_end(
    task_id: str,
    home_on_stop: bool,
    home_on_stop_triggers=None, *, execution_source=None, duration_s=None,
) -> None:
    """Optionally home joints when a selected terminal outcome is reached.

    ``home_on_stop_triggers`` is intentionally a small allow-list rather than an
    arbitrary event filter.  ``None`` keeps backwards compatibility for callers
    that predate the setting and means all supported outcomes.

    唯一例外：本 run 的厂商遥操会话 STOP 未落成（_teleop_state 仍 active）——
    机械臂所有权未真正交回，发 HOMING 会与遥操抢驱动权，此时跳过并记日志，
    由操作员走顶栏 /joint_zero 手动归零。"""
    if not home_on_stop:
        return
    # Calls from older integrations omitted the selector; retain their historical
    # unconditional behavior.  New /run calls always pass the explicit tuple.
    outcome_label = "legacy-undefined"
    if home_on_stop_triggers is not None:
        triggers = tuple(home_on_stop_triggers)
        outcome = _auto_home_outcome(task_id)
        outcome_label = outcome or "incomplete"
        # Keeping all three supported outcomes selected preserves the historical
        # safety default for VLA-only budget/early-exit paths that have no watcher
        # verdict.  Once the operator narrows the selector, unclassified endings
        # are intentionally fail-closed and do not trigger motion.
        legacy_all = (set(triggers) == set(_AUTO_HOME_TRIGGER_DEFAULTS)
                      and outcome is None)
        if outcome not in triggers and not legacy_all:
            print(f"[auto-home] run {task_id}: 结束类型 {outcome_label} "
                  f"未启用自动归零（启用: {','.join(triggers) or '无'}）", flush=True)
            return
    with _state_lock:
        teleop_still_active = bool(_teleop_state.get("active"))
    if teleop_still_active:
        print(f"[auto-home] run {task_id}: 厂商遥操未能退出，跳过自动归零"
              "（机械臂所有权未交回；处理遥操后走顶栏 /joint_zero）", flush=True)
        return
    # 触发侧归因：今后门禁再「意外开门」，这一行直接给出当时判定的 outcome，
    # 不用从哨兵哨兵翻旧账（run-5df28c65666b 教训：判定 error 被后续
    # stop 写入脚本装成 terminate 而触发归零）。
    print(f"[auto-home] run {task_id}: 结束类型 {outcome_label} "
          f"触发自动归零", flush=True)
    home_args = {"execution_source": execution_source} if execution_source is not None else {}
    if duration_s is not None:
        home_args["duration_s"] = duration_s
    _auto_home_after_run(task_id, **home_args)


def _auto_home_after_run(task_id: str, *, execution_source=None, duration_s=None) -> None:
    """Register automatic Home before releasing the run lock; execution stays asynchronous."""
    home_args = {"execution_source": execution_source} if execution_source is not None else {}
    if duration_s is not None:
        home_args["duration_s"] = duration_s
    _auto_home_internal(task_id, **home_args)


def _auto_home_internal(task_id: str, *, target: dict | None = None,
                        duration_s: float | None = None,
                        operation_id: str | None = None, execution_source=None) -> bool:
    """后台执行设备声明的归位路径并持续持有平台发车门控。

    关节归零自动标定（settings home_judge_auto_calibrate，2026-09 用户定调）：
    ReturnHome 的 RPC 是同步的（返回即关节已到位）——到位后立刻在本后台
    线程读位姿、写 home 球心。联动点就挂在这：每次关节归零（顶栏手动
    /joint_zero、任务结束自动归零，全平台仅此一条归零通道）走完都过它。
    主链路（run 线程 / HTTP 受理）从不等归零完成，标定跟在同一后台线程
    尾部，不添任何主进程延迟；标定失败只记日志（best-effort）。"""
    global _home_operation, _home_operation_info, _home_last_result
    if execution_source is None and target is None:
        from data_sources.run_source import active_run_source
        candidate = active_run_source(sys.modules[__name__])
        if candidate is not None and candidate.task_id == task_id:
            execution_source = candidate
    if execution_source is not None and (execution_source.task_id != task_id or target is not None):
        raise ValueError("回位任务与固定执行源不一致")
    selected_system0 = ((target or {}).get("machine_id")
                        or (execution_source.machine_id if execution_source is not None
                            else _system0_execution_id()))
    operation_id = str(operation_id or task_id)
    home_started = time.monotonic()
    with _state_lock:
        if _home_operation is not None:
            return False
        _home_operation = task_id
        _home_operation_info = {
            "operation_id": operation_id,
            "machine_id": (target or {}).get("machine_id"),
            "selected_system0": selected_system0,
            "duration_s": duration_s,
            "started_at": time.time(),
            "active": True,
        }
        _home_last_result = None
    _request_control_refresh()

    def _execute_home() -> None:
        global _home_last_result
        try:
            info = _motion_return_home(
                task_id, abandon_on_new_run=True, system0_id=selected_system0,
                target=target, duration_s=duration_s,
                **({"execution_source": execution_source} if execution_source is not None else {}))
        except Exception as exc:
            with _state_lock:
                _home_last_result = {
                    "operation_id": operation_id,
                    "machine_id": (target or {}).get("machine_id"),
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "arms": [],
                    "finished_at": time.time(),
                    "wall_elapsed_ms": round((time.monotonic() - home_started) * 1000),
                }
            print(f"[auto-home] run {task_id}: 自研归零失败 "
                  f"elapsed_s={time.monotonic() - home_started:.2f}: {type(exc).__name__}: {exc}", flush=True)
            return
        elapsed_s = time.monotonic() - home_started
        with _state_lock:
            _home_last_result = {
                **info,
                "operation_id": operation_id,
                "machine_id": info.get("machine_id") or (target or {}).get("machine_id"),
                "finished_at": time.time(),
                "wall_elapsed_ms": round(elapsed_s * 1000),
            }
        for arm in info.get("arms") or []:
            result = arm.get("result") or {}
            print(f"[auto-home] {task_id}: arm {arm.get('instance_id')} "
                  f"ok={bool(arm.get('ok'))} skipped={bool(arm.get('skipped'))} "
                  f"status={arm.get('status')} request_id={arm.get('request_id')} "
                  f"action_id={result.get('action_id')} "
                  f"outcome={result.get('outcome')}", flush=True)
        if not info.get("ok"):
            reason = str(info.get("error") or "unknown")
            if "took over" in reason:
                print(f"[auto-home] run {task_id}: 新任务已接管，本次自动归零让路"
                      "（不再下发）",
                      flush=True)
            else:
                print(f"[auto-home] run {task_id}: 自研归零被 motion 拒绝 "
                      f"elapsed_s={elapsed_s:.2f}: {reason}", flush=True)
            return
        print(f"[auto-home] run {task_id}: 回位已完成，mode={info.get('mode') or 'native_home'} "
              f"elapsed_s={elapsed_s:.2f}", flush=True)
        try:
            if (target is None
                    and bool(_settings_snapshot().get("home_judge_auto_calibrate"))
                    and _system0_execution_id() == selected_system0
                    and (execution_source is None or
                         _system0_motion_addr(selected_system0) == execution_source.motion_addr)):
                _auto_calibrate_home_ref(task_id, **({"execution_source": execution_source}
                                                    if execution_source is not None else {}))
        except Exception as exc:
            # 双保险：_auto_calibrate_home_ref 内部已逐点 best-effort，
            # 这里兜底任何意外——标定绝不许波及归零终局。
            print(f"[auto-home] run {task_id}: 自动标定异常（已忽略）: "
                  f"{type(exc).__name__}: {exc}", flush=True)

    def _release_home() -> None:
        global _home_operation, _home_operation_info
        with _state_lock:
            if _home_operation == task_id:
                _home_operation = None
            if (_home_operation_info or {}).get("operation_id") == operation_id:
                _home_operation_info = {**_home_operation_info, "active": False}
        _request_control_refresh()

    def _run() -> None:
        try:
            _execute_home()
        finally:
            _release_home()

    try:
        threading.Thread(
            target=_run, name=f"auto-home-internal-{task_id}", daemon=True
        ).start()
    except Exception as exc:
        _release_home()
        print(f"[auto-home] run {task_id}: 无法启动归零线程: {exc}", flush=True)
        return False
    return True


def _joint_zero_payload(operation: str, machine_id: str | None = None,
                        duration_s=None):
    """手动关节归零（顶栏按钮）：统一走平台自研 ReturnHome，不再调厂商 homing 任务。

    ``machine_id`` is optional.  Without it the current execution/legacy path is
    untouched (including the Desktop 1–4s setting).  With it only that registered
    RAP provider is targeted; selection and the live profile never change.
    """
    operation = str(operation or "start").strip().lower()
    if operation not in ("start", "stop", "query"):
        return {"ok": False, "error": "operation 必须是 start / stop / query"}, 400
    target_id = None
    if machine_id is not None:
        if not isinstance(machine_id, str) or not machine_id.strip():
            return {"ok": False, "code": "invalid_machine_id",
                    "error": "machine_id 必须是非空字符串"}, 400
        target_id = machine_id.strip()
    elif operation == "start":
        # Native Home default follows the P1 selected target through the SAME
        # explicit-machine path.  Legacy mode (None) keeps the old behaviour.
        native_getter = globals().get("_native_context_default_machine_id")
        if callable(native_getter):
            try:
                native_id = native_getter()
            except Exception as exc:  # NativeContextError: fail closed
                return {
                    "ok": False,
                    "code": str(getattr(exc, "code", "invalid_native_context")),
                    "error": str(exc),
                }, int(getattr(exc, "status", 503) or 503)
            if native_id:
                target_id = str(native_id).strip()
    duration_value = None
    if duration_s is not None:
        if isinstance(duration_s, bool) or not isinstance(duration_s, (int, float)):
            return {"ok": False, "code": "invalid_duration_s",
                    "error": "duration_s 必须是数字"}, 400
        duration_value = float(duration_s)
        if not math.isfinite(duration_value) or duration_value <= 0:
            return {"ok": False, "error": "duration_s 必须是有限正数"}, 400
    if duration_value is not None and target_id is None:
        return {"ok": False, "code": "invalid_duration_s",
                "error": "duration_s 需要显式 machine_id"}, 400

    if operation == "start":
        target = None
        if target_id:
            target, error, code = _registered_home_target(target_id)
            if error is not None:
                return error, code
        # Gate on the adapter's own Describe before accepting the operation.
        # A machine with no native ReturnHome and no move_joints (for example
        # X2Real) must get an explicit unsupported answer here: starting a
        # background home thread and reporting 200 made the button look
        # accepted while no motion ever happened.  Never substitute Env.Reset
        # (that is an episode reset, not a joint home).
        if target is None and not _system0_capability("joint_zero_available"):
            return {
                "ok": False,
                "error": "当前 System0 未声明关节归零能力（无 ReturnHome / move_joints）；不会发送环境 reset",
                "code": "joint_zero_unsupported",
            }, 409
        if not _run_lock.acquire(blocking=False):
            return {"ok": False, "error": "任务运行或收尾中，不能发起关节归零"}, 409
        operation_id = f"manual-{uuid.uuid4().hex[:12]}"
        try:
            if _home_operation is not None:
                return {"ok": False, "error": "关节回零正在进行"}, 409
            if not _auto_home_internal(
                    operation_id, target=target,
                    duration_s=duration_value if target is not None else None,
                    operation_id=operation_id):
                return {"ok": False, "error": "无法启动关节归零"}, 503
        finally:
            _release_run_lock()
        return {
            "ok": True, "operation": operation, "note": "关节归零已受理",
            "machine_id": target_id,
            "operation_id": operation_id,
            "duration_s": duration_value if target is not None else None,
        }, 200

    with _state_lock:
        info = dict(_home_operation_info or {})
        last = dict(_home_last_result or {})
        active = _home_operation is not None
    same_operation = bool(last.get("operation_id")) and (
        last.get("operation_id") == info.get("operation_id"))
    shown = last if (same_operation or not active) else {}
    payload = {
        "ok": True, "operation": operation,
        "active": active,
        "operation_id": info.get("operation_id") or shown.get("operation_id"),
        "machine_id": info.get("machine_id") or shown.get("machine_id"),
        "arms": list((shown.get("arms") or [])),
        "result": shown or None,
    }
    if operation == "stop":
        # There is no per-operation cancel RPC on this path.  Never emit a Stop
        # against the currently selected (possibly different) machine.
        payload["note"] = (
            "本次归零没有独立取消通道；未发送 Stop"
            if payload["machine_id"] else "ReturnHome 进行中可使用急停")
    else:
        payload["note"] = None
    return payload, 200


def _append_watcher_event(task_id, event):
    """Append one structured event to the active run's watcher audit stream."""
    with open(_run_file(task_id, "watcher.log"), "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"ts": time.time(), **event}, ensure_ascii=False) + "\n")


def _send_fallback_result(brain_url, brain_id, task_id, instruction, loop_rc, started_at,
                          run_mode=RUN_MODE_DEFAULT, stopped_by=None,
                          watcher_scheme=None, group_id=None):
    """Guaranteed terminal task_result when the watcher never reported (no result-marker),
    and the ONLY terminal report in run_mode=vla (no watcher exists). Delivered through
    the same Mailer contract as the watcher heads — spooled to the outbox ALWAYS (so a
    budget-exhausted end leaves a task_result trigger even with no brain inbox configured,
    just like a complete/error verdict does), POSTed to the brain when a reply address is
    configured. Never raises. Exactly-once vs the watcher: the marker is written only when
    the watcher's POST truly reached the brain, so the fallback fires iff it didn't."""
    verdict = "error" if (loop_rc is not None and loop_rc != 0) else "incomplete"
    if run_mode == "vla":
        # VLA-effect testing: there IS no judge, so the mail carries the motion outcome
        # and says so plainly instead of pretending a verdict.
        stopped_by = stopped_by or "budget"
        payload_reason = f"VLA-only run (no watcher); loop exited rc={loop_rc}"
        report = "（小脑报告 · 仅 VLA 模式）本次未启用 watcher，无终局判定；任务按预算/终止信号结束。可用 robot_status 查看 last_stop_reason。"
        sender = "vla"
    elif watcher_scheme == "agent":
        # External Agent selected: the platform did not run a judge.  Reflect
        # the Agent's accepted terminal verdict if there is one; otherwise the
        # run is incomplete, never a fabricated success.
        stopped_by = stopped_by or "agent_no_verdict"
        payload_reason = f"external Agent watcher; loop exited rc={loop_rc}"
        report = ("（小脑报告 · Agent 异步判定）本次由外部 Agent 判定，平台未启动"
                  "内置 watcher。Agent 未提交终局时只报告 incomplete/error。")
        sender = "agent"
    elif watcher_scheme == "none":
        # Passive execution: no judge exists, and no verdict may be invented.
        stopped_by = stopped_by or "no_judgement"
        payload_reason = f"passive run (watcher_scheme=none); loop exited rc={loop_rc}"
        report = ("（小脑报告 · 被动执行）本次未启用判定，没有 complete/error "
                  "判定；只报告执行链自身结束状态。")
        sender = "passive"
    else:
        stopped_by = stopped_by or "cerebellum_fallback"
        payload_reason = f"VLA loop exited (rc={loop_rc}) without a watcher verdict"
        report = "(小脑兜底报告)运行结束时 watcher 未上报结果——VLA 循环异常退出或 watcher 被提前终止。可用 robot_status 查看 last_stop_reason。"
        sender = "fallback"
    if watcher_scheme in {"agent", "none"}:
        current_runtime = _runtime_for_task(task_id, create=False)
        if current_runtime:
            snap = current_runtime.snapshot()
            if (snap.phase in {"stopped", "terminated"}
                    and snap.watcher_state in {"complete", "error"}):
                # A confirmed terminal decision already applied by the shared
                # reducer is the authoritative outcome.  Keep a non-zero loop
                # rc as error even if the decision said complete.
                if not (loop_rc is not None and loop_rc != 0
                        and snap.watcher_state == "complete"):
                    verdict = snap.watcher_state
                if watcher_scheme == "agent":
                    stopped_by = "agent_judgment"
                    payload_reason = "Agent judgment applied by the platform"
                    report = ("（小脑报告 · Agent 异步判定）Agent 的终局判定已经"
                              "平台 RuntimeCoordinator 生效。")
    # envelope 骨架与三个判定头的终局邮件同源（watcher_contract.build_task_result_
    # envelope）：兜底邮件没有判定头（watcher_type 留空不写）；无
    # Agent 终局时 verdict 永不为 complete（loop_rc 异常 = error，
    # 否则 incomplete）；run_mode/watcher_scheme 走 extra 合入——scheme 未配置
    # 时保留显式 null 键（与历史 wire 形状一致）。
    payload = build_task_result_envelope(
        task_id=task_id, instance_id=sender, brain_id=brain_id, instruction=instruction,
        verdict=verdict, reason=payload_reason, report=report, started_at=started_at,
        stopped_by=stopped_by, group_id=group_id or "",
        extra={"run_mode": run_mode, "progress": None, "watcher_scheme": watcher_scheme})
    # Same Mailer as watcher.py / human_watcher.py: spool first
    # (the observable channel of record — /mail tail and the console mail stream), then
    # POST when an inbox is configured. Send failures degrade to a status, never raise.
    # server 宿主的 Mailer 挂持久重试队列：大脑离线时 fallback 终局件退避重投
    #（短寿命 watcher 子进程保持一次性 best-effort，由本队列语义补足）。
    mailed = Mailer(outbox=MAIL_OUTBOX, brain_url=brain_url or None,
                    retry=mail_node()[1]).send(payload)
    print(f"cerebellum: fallback task_result (task={task_id}, verdict={verdict}, "
          f"status={mailed['status']})", flush=True)


def _send_reject_notice(brain_url, brain_id, task_id, instruction, reason,
                        report, stopped_by, card_id="", operator_id=""):
    """发车拒绝回执（2026-09-15 用户定调）：/run 被忙碌闸 / 机器人状态预检拒绝
    时，操作台已有 4xx/5xx 提示，但 Agent（大脑邮件链）下发的任务若就此沉默，
    大脑要等到自己的超时才知道没发车——必须回执拒绝原因。与 _send_fallback_
    result 同一 Mailer 契约：无 brain_url（网页调试下发）= 只落 outbox 自留
    （控制台邮件流可见，即「收件人就是平台自己」）；有 = POST 回大脑。
    elapsed 恒 0——run 从未开始。永不抛。"""
    try:
        payload = build_task_result_envelope(
            task_id=task_id, instance_id="reject", brain_id=brain_id,
            instruction=instruction or "", verdict="error", reason=reason,
            report=report, started_at=time.time(), stopped_by=stopped_by,
            group_id="", card_id=card_id or "", operator_id=operator_id or "",
            extra={"run_mode": None, "progress": None,
                   "watcher_scheme": None})
        mailed = Mailer(outbox=MAIL_OUTBOX, brain_url=(brain_url or "").strip() or None,
                        retry=mail_node()[1]).send(payload)
        print(f"cerebellum: run rejected notice (task={task_id}, "
              f"stopped_by={stopped_by}, status={mailed['status']})", flush=True)
    except Exception as exc:  # noqa: BLE001 - 回执失败绝不影响拒绝响应本身
        print(f"cerebellum: run rejected notice failed: "
              f"{type(exc).__name__}: {exc}", flush=True)


# 启动链已下沉 domains/run_launch.py（2026-09 拆分）：1546 行的 _launch_run 整体平移，
# 函数体逐行未改；被读的模块级状态/工具/常量（74 个）由子模块在调用时经 server 取。
# server 侧调用点与测试（server._launch_run 及其补丁面）零改动。
from domains.run_launch import (  # noqa: E402
    _launch_run,
)


# 状态快照域已下沉 domains/status.py（2026-09 拆分）：/status 的一站式快照与归位带读数。
# 历史下划线名原样再导入——server 侧调用点与测试（server._snapshot / server._home_zone_fields
# / server._home_zone_cache 等）零改动；被读的跨域状态由子模块在调用时经 server 取。
from domains.status import (  # noqa: E402
    _home_zone_cache,
    _home_zone_fields,
    _snapshot,
)


# ── 手眼自动标定（F9）：平台中转层 ───────────────────────────────────────────
# 语义分工：内参单源 = settings.trajectory_overlay.fx/fy/cx/cy（平台权威，
# motion 从请求里拿不信客户端自报）；解算/移动/检测全在 motion；结果由本层
# 落盘合并（写 settings.trajectory_overlay 的 camera_from_neutral 字段，
# width/height/note/calibrated_at 一并刷新——叠加开关的原则「残缺即拒」由
# 服务端 sanitizer 兜底）。

# 观测载荷的三路视图 = **motion 的 proto 字段名 = 规范流名**（M2 2026-09-17）。
# 这里原有一张 `(proto 字段, 旧 stream_id)` 翻译表（front_rgb/left_wrist_rgb/
# right_wrist_rgb）；流名归一之后该表退化为恒等映射，直接删掉——观测载荷从此刻起
# 只发规范流名，历史键名由消费方（含 L4 的 VIEW_LABELS）用
# `bindings.vendor_camera.canonical_stream()` 在边界归一。
#
# M4 2026-09-17：这行**不再手写**——直接取通道层的 `RGB_STREAMS`。顺序就是载荷里
# `images[]` 的顺序（front/left/right，注册过的观测契约），新增或改名一路相机只改
# 规范一处，这里跟着变。缺 bindings 包时退回同一份字面量，但把原因记在
# `_CAMERA_VIEW_FIELDS_ERROR` 里，自检/日志可以说清楚"是降级不是设计"。
try:
    from bindings.vendor_camera import RGB_STREAMS as _RGB_STREAMS  # noqa: PLC0415
    _CAMERA_VIEW_FIELDS_ERROR = ""
except Exception as _exc:  # noqa: BLE001
    _RGB_STREAMS = ("camera_front", "camera_left", "camera_right")
    _CAMERA_VIEW_FIELDS_ERROR = f"{type(_exc).__name__}: {_exc}"

_CAMERA_VIEW_FIELDS = tuple(_RGB_STREAMS)

# System 0 observation latest-value cache. It starts only when /obs or a latest-frame
# reader asks for data, then stops after a short idle period. WHEP video therefore
# does not also consume GetObs in the background. A grounding capture explicitly
# bypasses this cache because annotation requires an exact newly frozen frame set.
OBS_CACHE_ENABLED = str(os.environ.get("XR_OBS_CACHE_ENABLED", "1")).strip().lower() \
    not in {"0", "false", "off", "no"}
try:
    OBS_CACHE_HZ = max(0.1, min(30.0, float(os.environ.get("XR_OBS_CACHE_HZ", "10"))))
except (TypeError, ValueError):
    OBS_CACHE_HZ = 10.0
try:
    OBS_CACHE_MAX_AGE_S = max(
        0.05, min(5.0, float(os.environ.get("XR_OBS_CACHE_MAX_AGE_S", "0.75"))))
except (TypeError, ValueError):
    OBS_CACHE_MAX_AGE_S = 0.75
try:
    OBS_CACHE_IDLE_TIMEOUT_S = max(
        0.25, min(30.0, float(os.environ.get("XR_OBS_CACHE_IDLE_TIMEOUT_S", "2"))))
except (TypeError, ValueError):
    OBS_CACHE_IDLE_TIMEOUT_S = 2.0


_GROUNDING_IMAGE_FILES = {
    "camera_left": "left.jpg",
    "camera_front": "front.jpg",
    "camera_right": "right.jpg",
}


# grounding_id 形状校验（_valid_grounding_id）与目录/清单/就绪读取视图
# （_grounding_dir/_grounding_manifest/_ready_grounding）已平移 grounding.py。

def _motion_safe_stop(reason, *, motion_addr=None):
    """运动服务软停（SafeStop）：机械臂就地保持姿态。

    **这是我们自己的停**，不是厂商急停：RPC 落在小脑 motion 服务
    （/cerebellum.motion.v1.CerebellumMotion/SafeStop → controller.safe_stop），
    实现是「stop 序列 +1 → 在飞 chunk 在下一拍发现并就地发保持帧（_hold_current_locked）
    → 从臂末端控制器保持位姿」。物理急停按钮（厂商硬件回路）才是唯一硬停止，本函数
    从不触碰它，也不调用任何厂商停机 API。

    best-effort：压哨/确认场景的物理停止绝不能反过来阻塞业务路径，任何异常都吃成
    ok:false 应答。空转时幂等（没有在飞运动 → 只留下一次 stop 序列推进）。"""
    try:
        stub, timeout = (_stub(10.0, motion_addr=motion_addr)
                         if motion_addr is not None else _stub(10.0))
        resp = stub.SafeStop(SafeStopRequest(reason=reason), timeout=timeout)
        return {"ok": bool(resp.ok), "request_id": resp.request_id,
                "elapsed_ms": resp.elapsed_ms, "error": resp.error}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# 运行控制 payload 域已下沉 domains/run_control.py（2026-09 拆分）：/stop /pause /resume /
# /terminate 四个操作实现（安全停、暂停属主交接、终止收尾）。历史下划线名原样再导入——
# server 侧调用点与测试（server._stop_payload / server._terminate_payload 等）零改动。
from domains.run_control import (  # noqa: E402
    _stop_payload,
    _stop_request_payload,
    _pause_payload,
    _resume_payload,
    _terminate_payload,
)


# ─── F5.3 语音链路落档（replay-alignment-audit.md 症状 3）──────────────────
# 语音时刻此前只有「提交时刻」一个钟：录音窗口（什么时候开口/闭嘴）与识别
# 往返（说了多久才出字）全程无档。两个逐 run 产物补齐：
#   asr_markers.jsonl  录音窗口边界（前端 begin/end 各上送一次，server 墙钟为主）
#   asr_used.jsonl     每次识别透传（收到请求/返回的时刻、文本、language）


def _active_task_or_409():
    """The active task_id, or None — all run-control endpoints answer 409 when idle."""
    return _snapshot()["active_task_id"]


def _takeover_judge_equivalent_target(snap):
    """接管等效判定的本 run 目标（"" = 本 run 不等效）。

    发射门（run_request）已按「主开关 + 目标 ∈ 方案能力上限 ∩ 本次圈选」放过；
    这里再对运行态快照复核一遍（等价 _human_assist_payload 侧对人工点击的
    _watcher_state_enabled 兜底）——快照演化/旧 run 灰区下绝不越权记账。"""
    if not snap.get("active_takeover_judge_equivalent"):
        return ""
    state = str(snap.get("active_takeover_judge_equivalent_state")
                or "").strip().lower()
    if state not in ("complete", "mistake", "error"):
        return ""
    if not _watcher_state_enabled(snap, state):
        return ""
    return state


# 实体输入域已下沉 domains/input_buttons.py（2026-09 拆分）：按键映射常量、按下沿邮箱、
# 按键状态表、弹窗开关与按键分发、ROS2 监听器。历史下划线名原样再导入——server 侧调用点
# 与测试（server._takeover_button_status / server._start_takeover_button_listener 等）零
# 改动；弹窗共享状态与跨域工具由子模块经 server 取。
from domains.input_buttons import (  # noqa: E402
    _TAKEOVER_BUTTON_TOPIC,
    _TAKEOVER_BUTTON_FIELD,
    _COMPLETE_BUTTON_FIELD,
    _ERROR_BUTTON_FIELD,
    _MISTAKE_BUTTON_FIELD,
    _DIALOG_CONFIRM_BUTTON_FIELD,
    _DIALOG_CANCEL_BUTTON_FIELD,
    _TAKEOVER_BUTTON_ENABLED,
    _takeover_button_lock,
    _takeover_button_action_lock,
    _takeover_button_status,
    _physical_button_event_lock,
    _physical_button_event,
    _physical_button_events,
    _record_physical_button,
    _physical_button_snapshot,
    _physical_button_events_snapshot,
    _clear_physical_button_events,
    _human_dialog_button,
    _human_dialog_payload,
    _human_button_action,
    _RisingEdgeButton,
    _takeover_button_toggle,
    _msg_stamp_unix_ms,
    _operator_input_target,
    _adapter_input_target,
    _rap_operator_input_target,
    _adapter_input_status,
    _rap_input_status,
    _handle_adapter_input,
    _start_takeover_button_listener,
)


# The HUMAN judge's vocabulary: complete = 完成 (success), error = 失败 (same token the
# VLM stop_states use, so history chips / mail success semantics stay one vocabulary).
# "failure" is accepted as an alias for API friendliness.
# 人工判定域已下沉 domains/human_judge.py（2026-09 拆分）：判定状态开关、连击台账、
# /human-assist 与 /verdict 的 payload、理由落盘链、保持/纠偏。历史下划线名原样再导入
# ——server 侧调用点与测试（server._verdict_payload / server._human_assist_payload 等）
# 零改动；被读的跨域状态（_active / _takeover / _human_streak_lock …）由子模块经 server 取，
# 因此 patch server._active 这类测试手段继续有效。
from domains.human_judge import (  # noqa: E402
    HUMAN_VERDICTS,
    WATCHER_STATE_LABELS,
    _watcher_state_enabled,
    _human_target_context,
    _fresh_plan_target,
    _record_human_streak,
    _sync_human_complete_plan,
    _human_judgment_need,
    HUMAN_INPUT_OPERATOR_CHANNEL,
    _human_input_aliases,
    _human_assist_payload,
    _takeover_hold_payload,
    _takeover_reason_lock,
    _takeover_reason_record,
    _takeover_reason_payload,
    _verdict_payload,
    _hold_payload,
    CORRECTION_ACTIONS,
    _correction_payload,
)


# 直播收发件箱（/mails）：与 /mail 的字节游标 tail 是**两件事**——tail 面向
# 「跟着看新行」，这里是「这一封封邮件分别是什么」（类别/等级/投递/收件人），
# 节点形状与回放 F12 Mails 轨道同源，前端两张卡片一套词表。进程级 JsonlCache
# 让 1MB 级 outbox 每轮只读新增尾部（增量账本，截断/轮转整段重来）。
_MAIL_VIEW_CACHE = mail_view.JsonlCache()


def _mails_payload(query):
    params = parse_qs(query)
    scope = (params.get("scope", ["run"])[0] or "run").strip()
    task_id = (params.get("task_id", [""])[0] or "").strip()
    if not task_id:
        task_id = str(_snapshot().get("active_task_id") or "")
    if task_id and not _valid_task_id(task_id):
        return {"error": "invalid task_id"}, 400
    # ── 订阅式拉取（since=cursor）──────────────────────────────────────
    # 没有邮件系统的 Harness 用这条：带上次的 cursor 回来，有新件立即返回；
    # wait_s>0 时最多等这么久（长轮询），不必空转轮询。
    since_raw = str(params.get("since", [""])[0] or "").strip()
    if since_raw:
        try:
            since = max(0, int(since_raw))
        except ValueError:
            return {"ok": False, "error": "since 必须是非负整数游标"}, 400
        try:
            wait_s = max(0.0, float(params.get("wait_s", ["0"])[0] or 0))
        except ValueError:
            wait_s = 0.0
        window = mail_stream.tail_rows(MAIL_OUTBOX, since=since, wait_s=wait_s)
        rows = window["rows"]
        if task_id and scope != "all":
            rows = [row for row in rows
                    if str((row.get("mail") or {}).get("task_id") or "") == task_id
                    or str((row.get("mail") or {}).get("thread_id") or "") == task_id
                    or str((row.get("mail") or {}).get("correlation_id") or "") == task_id]
        return {"ok": True, "task_id": task_id or None, "scope": scope,
                "rows": rows, "count": len(rows),
                "cursor": window["cursor"], "generation": window["generation"],
                "reset": window.get("reset", False),
                "waited_ms": window.get("waited_ms"),
                "total": window.get("total"),
                "note": "把 cursor 原样带回即可继续订阅（durable）。"}, 200
    payload = mail_view.mail_boxes_payload(
        task_id, scope,
        outbox_path=MAIL_OUTBOX, mailbox_root=MAILBOX_ROOT, runs_root=RUNS_ROOT,
        cache=_MAIL_VIEW_CACHE)
    # 订阅位点 + webhook 订阅摘要（读一次就能自己接着拉/看推送是否健康）
    try:
        payload["cursor"] = mail_stream.outbox_cursor(MAIL_OUTBOX)
        payload["generation"] = mail_stream.read_generation(MAIL_OUTBOX)
    except Exception:  # noqa: BLE001
        pass
    try:
        payload["subscribers"] = mail_subscribers.list_subscribers()
        payload["relay"] = {key: value for key, value
                            in mail_subscribers.relay_status().items()
                            if key != "subscribers"}
    except Exception:  # noqa: BLE001
        pass
    return payload, 200


# 行级分页的 limit 上限（行 = 顶层行：组行算 1 条，组员不占页额）。超出钳到
# 上限而不是报错——页大小是展示选择，不是契约，前端随时可能带着旧值回来。
TASKS_PAGE_LIMIT_MAX = 200


def _json_safe(obj):
    """Recursively rewrite non-finite floats to None. json.dumps keeps allow_nan=True by
    default, which emits bare `NaN`/`Infinity` literals that strict parsers (browser
    JSON.parse included) reject — and the motion service CAN surface NaN (e.g. a joint read on a
    fault), which would otherwise break the whole /state or /obs response."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


# ── Unified control-plane read/write surface ────────────────────────────────
#
# The legacy endpoints remain the canonical implementation for each domain;
# these helpers only compose them behind one discoverable contract.  Keeping
# the dispatcher here (rather than in control_plane.py) is intentional: only
# this module knows how to read the server's in-memory state and how to invoke
# the existing validators.  The lock/normalization primitives themselves stay
# dependency-free and are imported above, so CLI/MCP clients need no server
# internals.

# 控制面域已下沉 domains/control_plane.py（2026-09 拆分）：域判定与脱敏公开态、租约闸门、
# 锁/策略/VLA/系统/卡片操作与 /control* 两个入口。历史下划线名原样再导入——server 侧调用点
# 与测试（server._control_guarded / server._control_plane_snapshot 等）零改动；被读的跨域
# 状态与各域 payload 由子模块在调用时经 server 取。
from domains.control_plane import (  # noqa: E402
    _CONTROL_DOMAIN_ALIASES,
    _control_domain,
    _control_public,
    _control_vla_metadata,
    _control_vla_payload,
    _control_selected_domains,
    _control_plane_snapshot,
    _control_request_parts,
    _control_guarded,
    _control_result,
    _control_lock_operation,
    _control_actor,
    _control_policy_operation,
    _control_normalized_operation,
    _control_nested_document,
    _control_task_id,
    _control_run_operation,
    _control_plane_operation,
)


# RuntimeOverrides 运行态域已下沉 domains/runtime_ops.py（2026-09 拆分）：乐观并发守卫、
# legacy 侧同步与终局归档、/api/v1/runs/<id> 的 runtime 类操作。历史下划线名原样再导入
# ——server 侧调用点与测试（server._runtime_sync_legacy_human / server._runtime_finalize_legacy
# 等）零改动；被读的跨域状态与各操作 payload 由子模块经 server 取。
from domains.runtime_ops import (  # noqa: E402
    _runtime_revision_guard,
    _runtime_legacy_effects,
    _runtime_sync_legacy_human,
    _runtime_finalize_legacy,
    _runtime_watcher_scheme,
    _runtime_operation_payload,
    _runtime_operation_payload_locked,
)


from domains.run_admission import _submit_run_unlocked


# 动作域（2026-10）：把「推理」与「执行」拆成两个原子操作，再由 _action_run_direct
# 组装成 MCP motion_run 的预算循环。推理复用 cerebellum_robot.vla.infer_action_chunk、
# 绝不 spawn motion_loop；执行复用 RobotRpc.execute_action_chunk（不锚定实时位姿）。
# 历史下划线名原样再导入，HTTP/MCP 两侧共用同一实现。
from domains.action_ops import (  # noqa: E402
    _action_infer_direct,
    _action_execute_direct,
    _action_run_direct,
    _action_record_payload,
    lookup_action_execution,
)
from domains.ui_snapshot import _ui_snapshot_payload  # noqa: E402

# Agent 面（2026-10）：一次调用读全页面 / 一次调用写全配置。只是既有 payload
# 的汇总与事务，事实来源仍在各域；HTTP /agent-surface 与 MCP 共用这两个入口。
from domains.agent_surface import (  # noqa: E402
    _platform_read_payload as _platform_read_payload,
    _platform_write_payload as _platform_write_payload,
)

# 平台自带 MCP（2026-10）：同一进程、同一端口暴露 MCP 工具面（/mcp）。
# 与 platform_mcp.py 共用同一份工具声明与执行语义（loopback 到本进程 API）。
from agent_mcp import rpc as _agent_mcp_rpc  # noqa: E402
import mcp_toolsets  # noqa: E402

# 统一扩展 profile 的 mcp-toolset lookup：启动时从唯一已构建的
# ExtensionRegistry.selected("mcp-toolset") 装配一次，/mcp 每个请求复用。
# 未设置 profile 时它同样是空 lookup，普通/冻结 tools/call 不会构造 provider。
_mcp_toolset_lookup = None
_mcp_toolset_lookup_lock = threading.Lock()


def _assemble_mcp_toolset_lookup():
    """Build the shared toolset lookup from the one boot registry.

    The registry is the single source of truth: it parses the unified profile,
    discovers the declarative candidates and fails closed on disabled/duplicate/
    malformed entries.  ``selected("mcp-toolset")`` is snapshotted once; the
    route reuses this lookup so neither tools/list nor tools/call re-reads the
    profile.  A failure propagates to the caller, which keeps the core MCP wire
    surface alive with an empty lookup.
    """
    global _mcp_toolset_lookup
    with _mcp_toolset_lookup_lock:
        if _mcp_toolset_lookup is None:
            # Reuse the process-boot snapshot.  A refresh here would parse the
            # profile a second time after System0/VLA captured their views.
            registry = extension_registry()
            lookup = mcp_toolsets.lookup_from_extension_registry(registry)
            mcp_toolsets.report_diagnostics(
                getattr(lookup, "diagnostics", ()) or ())
            _mcp_toolset_lookup = lookup
        return _mcp_toolset_lookup


# RAP 注册机（2026-10）：能力目录 / 转发 / 动态工具投递策略。
from domains.rap import (  # noqa: E402
    rap_catalog_payload as _rap_catalog_payload,
    rap_dynamic_tools as _rap_dynamic_tools,
    rap_registry_payload as _rap_registry_payload,
    rap_snapshot_payload as _rap_snapshot_payload,
)

def _install_diagnostic_handlers() -> None:
    """SIGUSR1 -> 全线程栈转储；SIGUSR2 -> 线程普查（累计 CPU · TID · 名字 · 栈）。

    2026-09-11 资源审计补装：motion 侧早就有这两个钩子，平台侧一直只能靠外部
    工具——而容器没有 CAP_SYS_PTRACE（py-spy/gdb 都 attach 不上），于是「平台
    进程空闲时那 12.8% 核是谁烧的」答不出来（实测两个无名线程 8.2% + 2.5%）。
    与 motion 同款：SIGUSR1 走 faulthandler（异步信号安全，进程卡死也能吐栈），
    SIGUSR2 走 Python 信号处理（需要 GIL，换来线程名与累计 CPU）。

    用法：
        docker exec xr-cerebellum kill -USR2 $(pgrep -f 'platform/server.py')
        docker logs --tail 60 xr-cerebellum
    """
    import os
    import signal
    import traceback

    try:
        import faulthandler
        faulthandler.register(signal.SIGUSR1, file=sys.stdout, all_threads=True,
                              chain=False)
        print("[platform] SIGUSR1 = 全线程栈转储（排查用）", flush=True)
    except Exception as exc:  # noqa: BLE001 - 诊断能力缺失不影响控制面
        print(f"[platform] stack dump handler unavailable: {exc}", flush=True)

    def _census(signum, frame):
        frames = sys._current_frames()
        rows = []
        for thread in threading.enumerate():
            stack_frame = frames.get(thread.ident)
            stack = (traceback.extract_stack(stack_frame)
                     if stack_frame is not None else [])
            tip = " <- ".join(
                f"{os.path.basename(entry.filename)}:{entry.lineno}:{entry.name}"
                for entry in stack[-4:]
            )
            ticks = -1
            try:
                with open(f"/proc/self/task/{thread.native_id}/stat",
                          encoding="utf-8") as handle:
                    fields = handle.read().rsplit(")", 1)[1].split()
                ticks = int(fields[11]) + int(fields[12])
            except Exception:  # noqa: BLE001 - 采不到就记 -1，不影响其余行
                pass
            rows.append((ticks, thread.name, thread.native_id, len(stack), tip))
        rows.sort(key=lambda row: row[0], reverse=True)
        print(f"[platform-census] {len(rows)} threads "
              "(cumulative cpu ticks desc; 两次差值 = 期间占用)", flush=True)
        for ticks, name, tid, depth, tip in rows[:26]:
            print(f"  cpu={ticks:>9} tid={tid} {str(name)[:26]:26} "
                  f"depth={depth:2} {tip}", flush=True)

    try:
        signal.signal(signal.SIGUSR2, _census)
        print("[platform] SIGUSR2 = 线程普查（排查用）", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[platform] thread census handler unavailable: {exc}", flush=True)
recordings.set_motion_addr_provider(_system0_motion_addr)


def _read_heartbeat_metrics() -> dict:
    """心跳的读数（全部 best-effort；读不到就不带那个字段）。"""
    fields: dict = {}
    try:
        with open("/proc/loadavg", encoding="ascii") as handle:
            fields["load1"] = handle.read().split()[0]
    except (OSError, ValueError, IndexError):
        pass
    for key, out_key in (("MemAvailable", "mem_available_mb"),
                         ("SwapFree", "swap_free_mb")):
        try:
            with open("/proc/meminfo", encoding="ascii") as handle:
                for line in handle:
                    name, _, rest = line.partition(":")
                    if name == key:
                        fields[out_key] = int(rest.split()[0]) // 1024
                        break
        except (OSError, ValueError, IndexError):
            pass
    try:
        fields["threads"] = threading.active_count()
    except Exception:  # noqa: BLE001
        pass
    try:
        fields["finalize_inflight"] = recordings._finalize_inflight
    except Exception:  # noqa: BLE001
        pass
    try:
        fields["active_task"] = _active.get("task_id") or "idle"
    except Exception:  # noqa: BLE001
        pass
    return fields


def _start_heartbeat_thread(interval_s: float = 30.0) -> None:
    """每 interval 秒一行结构化心跳——整机假死前日志里的「最后遗言」。

    不参与任何控制流：读失败/日志失败都静默，线程 daemon 随进程走。
    """
    log = logging.getLogger("xr.heartbeat")

    def _loop() -> None:
        while True:
            try:
                if _background_stop.wait(max(5.0, float(interval_s))):
                    return
                log.info(logging_setup.heartbeat_line(**_read_heartbeat_metrics()))
            except Exception:  # noqa: BLE001 - 心跳绝不上抛
                pass

    _background_thread(target=_loop, name="xr-heartbeat", daemon=True).start()


def submit_run(req, *, headers=None, timing_started_ns=None, timing_request_id=None):
    """Admit one task without HTTP; return the existing (payload, status) contract.

    Python callers use the same control lock, actor policy, validation and
    startup acknowledgement as POST /run. The caller owns the process lifetime.
    """
    headers = headers or {}
    with _control_guarded(control_plane.path_domains('/run'),
                          owner=headers.get('X-Control-Owner', ''),
                          token=headers.get('X-Control-Lock', ''),
                          actor=headers.get('X-Control-Actor', '')):
        return _submit_run_unlocked(req, timing_started_ns=timing_started_ns,
                                    timing_request_id=timing_request_id)


def __getattr__(name):
    # Legacy imports can request the HTTP surface without loading it for SDK use.
    if name in ('Handler', 'main'):
        from . import http_api
        return getattr(http_api, name)
    raise AttributeError(name)


_background_started = False
_background_stop = threading.Event()
_background_threads = []
_background_lock = threading.Lock()

def _background_thread(*args, **kwargs):
    thread = threading.Thread(*args, **kwargs)
    _background_threads.append(thread)
    return thread


# One process-local revision stream backs every browser tab.  REST remains a
# supported writer; ResponseMixin publishes after a successful response commit.
_state_events = StateEventHub()


def _stream_projection():
    state = _snapshot()
    state["config_revision"] = settings_revision()
    state["source_epoch"] = _control_context().get("source_epoch", 0)
    # A running timer is computed by the browser; it must not create events at
    # 40 Hz while everything else is unchanged.
    if isinstance(state.get("takeover"), dict):
        state["takeover"].pop("active_duration_ms", None)
    return _json_safe(state)


_state_events._capture = _stream_projection
try:
    _state_projector_idle_s = max(
        0.025, float(os.environ.get("XR_STATE_PROJECTOR_IDLE_S", "0.5")))
except (TypeError, ValueError):
    _state_projector_idle_s = 0.5
_state_projector = StateProjector(
    _state_events,
    idle_interval_s=_state_projector_idle_s,
    # Active runs keep the compatibility poll at the low-latency cadence;
    # idle pages are event-driven and only fall back to the slower legacy poll.
    is_active=lambda: bool(_active.get("task_id")),
)


def _authoritative_snapshot():
    if _state_projector._thread:
        message = _state_events.snapshot_message()
        return {**message["state"], "state_revision": message["revision"],
                "boot_id": message["boot_id"]}
    return {**_snapshot(), "state_revision": _state_events.revision,
            "boot_id": _state_events.boot_id}


def _control_command_dispatch(command):
    """Execute a websocket command through the existing control helpers."""
    path = Handler._strip_api_prefix(str(command.get("path") or ""))
    body = command.get("body") if isinstance(command.get("body"), dict) else {}
    action = str(command.get("action") or "").strip().lower()
    routes = {"complete": "/human-assist", "takeover": "/takeover",
              "cancel_takeover": "/takeover", "stop": "/stop",
              "pause": "/pause", "resume": "/resume",
              "terminate": "/terminate", "verdict": "/verdict"}
    if not path or path == "/command":
        path = routes.get(action, "")
    if action == "complete":
        body = {"action": "complete", **body}
    elif action == "cancel_takeover":
        body = {"action": "cancel", **body}
    if not path.startswith("/"):
        path = "/" + path
    if path not in {"/stop", "/pause", "/resume", "/terminate", "/takeover",
                    "/human-assist", "/verdict"}:
        return {"ok": False, "status": "rejected", "error": "unsupported command"}
    domains = control_plane.path_domains(path)
    # Stop is the safety path: it must never wait for the run-domain RLock held
    # by an in-flight execute.  Other commands keep the full domain guard.
    guard = (nullcontext() if path == "/stop"
             else (control_plane.request_guard(
                 domains,
                 actor=str(command.get("operator_id") or "web"),
                 owner=command.get("control_owner"),
                 token=command.get("control_token"))
                   if domains else nullcontext()))
    with guard:
        if path == "/stop":
            payload, code = _stop_request_payload(body)
        elif path == "/pause":
            payload, code = _pause_payload()
        elif path == "/resume":
            payload, code = _resume_payload()
        elif path == "/terminate":
            payload, code = _terminate_payload(str(body.get("reason", "")))
        elif path == "/takeover":
            payload, code = _takeover_payload(action=body.get("action"),
                source=str(command.get("client_id") or "web"),
                pressed_at_unix_ms=command.get("client_timestamp_ms"))
        elif path == "/human-assist":
            payload, code = _human_assist_payload(body.get("action"), body.get("note"),
                finalize_reason=bool(body.get("finalize_reason")),
                source=str(command.get("client_id") or "web"),
                target_correction_episode=body.get("correction_episode"), step=body.get("step"))
        else:
            payload, code = _verdict_payload(body.get("verdict"), str(body.get("note") or ""),
                step=body.get("step"), source=str(command.get("client_id") or "web"),
                want_correction_episode=body.get("correction_episode"))
    result = {"status": int(code), "body": dict(payload or {})}
    if int(code) < 400 and payload.get("ok", True):
        _state_projector.request_refresh()
    return result


def _control_context():
    active = _active
    task_id = active.get("task_id")
    epoch = active.get("authority_epoch")
    if epoch is None and task_id:
        try:
            epoch = (_runtime_snapshot_payload(task_id) or {}).get("authority_epoch")
        except Exception:
            epoch = 0
    return {"task_id": task_id,
            "source_epoch": epoch if epoch is not None else 0,
            "boot_id": _state_events.boot_id}


_control_arbiter = CommandArbiter(_control_command_dispatch, hub=_state_events,
                                  context=_control_context)
_control_stream = ControlStream(_state_events, _control_arbiter)


def _control_ws_relay(handler, path, query):
    return control_stream.relay(handler, path, query, _control_stream.port)



def _start_mail_relay():
    """Start the mail subscriber relay once per process (idempotent, best effort).

    只做加法通道：outbox 仍是事实源；订阅为空时开销≈每秒一次 stat。
    """
    try:
        return mail_subscribers.start_relay(outbox_path=MAIL_OUTBOX)
    except Exception as exc:  # noqa: BLE001 - relay failure must not block boot
        print(f"[mail] subscriber relay 未启动：{type(exc).__name__}: {exc}", flush=True)
        return {"running": False, "error": f"{type(exc).__name__}: {exc}"}


_observation_service = None
_command_service = None
_media_relay = None


def _start_data_plane():
    global _observation_service, _command_service, _media_relay
    def addresses():
        return {connection.get("motion_addr") for connection in SYSTEM0_REGISTRY.connections.values()
                if connection.get("motion_addr")} | {_system0_motion_addr()}
    if _observation_service is None:
        from observations.service import Service
        from observations.ipc import Server
        _observation_service = Server(Service(allowed=addresses)).start()
    if _media_relay is None:
        from observations.media_http import Endpoint
        def media_address(device):
            return _system0_motion_addr(device) if device in SYSTEM0_BY_ID else None
        def media_selection():
            import system0_devices
            with SYSTEM0_LOCK:
                devices=system0_devices.payload(_system0,SYSTEM0_BY_ID)
                return ((devices.get('slave') or {}).get('system0') or _system0['system0'],
                        _system0.get('updated_at'))
        _media_relay=Endpoint(_observation_service.service,media_address,media_selection).start()
    if _command_service is None:
        from execution.gateway import Gateway
        from execution.ipc import Server as CommandServer
        observations=_observation_service.service
        def reset_finished(address, confirmed):
            observations.reset_finished(address, confirmed)
            # A confirmed stop can recover a failed reset. Loading operations
            # retain their owner; only terminal diagnostics may be cleared.
            changes = globals().get('_scene_changes_controller')
            if confirmed and changes is not None:
                with SYSTEM0_LOCK:
                    machines = [key for key, value in SYSTEM0_REGISTRY.connections.items()
                                if value.get('motion_addr') == address]
                for machine in machines:
                    changes.clear(machine)
        _command_service = CommandServer(Gateway(addresses,
            on_reset_begin=observations.suspend,
            on_reset_end=reset_finished)).start()


def start_background_services():
    global _mcp_toolset_lookup
    _start_data_plane()
    from action_models import rap as application_rap
    def model_observation(option):
        from domains.action_ops import _require_system0_selection, _required_sources, _resolved_profile
        from cerebellum_robot.robot_rpc import model_observation_snapshot
        def selection_stamp():
            with SYSTEM0_LOCK:
                selected=(_system0.get('system0'),_system0.get('updated_at'))
            return selected,_system0_execution_id(),_system0_motion_addr()
        before=selection_stamp()
        _require_system0_selection()
        address=before[2]
        transport=motion_client.stub_raw(address)
        from cerebellum_robot.action_rap import model_image_policy, model_uses_device_binding
        from action_models.rap import model_contract
        contract = model_contract(option)
        payload, state = model_observation_snapshot(transport, address,
            timeout=5, image_policy=model_image_policy(contract))
        images=payload['jpeg_views'];provenance=payload['metadata']
        required=_required_sources(_resolved_profile(option))
        missing=[key for key in required if key not in images]
        if payload.get('error') or missing:
            raise ValueError('fresh complete System0 observation unavailable')
        observation=dict(images=images,state=dict(state),provenance={**provenance,
            '_capture_timing':payload['capture_timing'],'_capture_source':payload['capture_source']})
        if model_uses_device_binding(contract):
            from cerebellum_robot.action_binding import bind_observation
            observation['rap_binding']=bind_observation(transport,state,5)
        if before != selection_stamp():
            raise ValueError('System0 binding changed while capturing model observation')
        return observation
    from action_models.connection import ConnectionResolver
    from data_sources.run_source import active_run_source
    from functools import partial
    model_connection = ConnectionResolver(
        lambda: active_run_source(sys.modules[__name__]),
        partial(_system0_vla_backend, return_option=True))
    application_rap.start(observe=model_observation,system0=_system0_snapshot,resolve=model_connection)
    # Bounded single-use motion prewarm (production only): importing server or
    # client.runtime never starts this; the explicit resident entry point does.
    # The child imports motion_loop/deps and waits; it constructs no bridge,
    # loads no credentials and performs no service/ROS/motion work before a run
    # claims it. The one standby is opt-out via CEREBELLUM_MOTION_PREWARM=0.
    try:
        motion_prewarm.start(
            python=PY,
            cwd=EXAMPLES,
            base_env=_source_env(),
            diag_dir=os.path.join(RUNS_ROOT, ".motion_prewarm"),
            is_motion_active=lambda: bool(_active.get("task_id")),
        )
    except Exception as exc:  # noqa: BLE001 - prewarm is an optimization
        print(f"[motion-prewarm] start failed: {type(exc).__name__}: {exc}",
              flush=True)
    _state_projector.start()
    _control_stream.start()
    _start_mail_relay()
    """Start Client-owned queues and monitoring once per resident runtime."""
    global _background_started
    with _background_lock:
        if _background_started:
            return
        _background_started = True
        _background_stop.clear()
    # Assemble the toolset lookup once, before /mcp starts serving.  A malformed
    # profile is reported by startup_lookup and stays fail-closed; it must never
    # turn into a per-request file read.
    try:
        _assemble_mcp_toolset_lookup()
        print("[mcp-toolsets] startup lookup assembled", flush=True)
    except Exception as exc:  # noqa: BLE001 - MCP extension is optional
        _mcp_toolset_lookup = lambda kind, extension_id: None
        print(f"[mcp-toolsets] startup lookup failed: {type(exc).__name__}: "
              f"{exc}; toolsets stay off", flush=True)
    _system0_inputs.start(SYSTEM0_REGISTRY.connections, SYSTEM0_BY_ID)
    logging_setup.setup_platform_logging()
    # 常驻回看流（2026-10-27）：look 要能回看最近十几分钟，就必须 24×7 收 WHEP，
    # 不能只在任务录制期间收。失败只记状态（look 会自动回退到 GetObs 当前帧/
    # JPEG 帧环），绝不拖慢平台启动。
    try:
        resident = _start_resident_look()
        if resident.get("ok"):
            print(f"look stream: resident WHEP pipe started "
                  f"(ring {resident.get('ring') or {}})", flush=True)
        else:
            print(f"look stream: 不可用（{resident.get('error')}）——"
                  "look 回看将退回 GetObs/JPEG 帧环", flush=True)
    except Exception as exc:  # noqa: BLE001 - 回看是增强
        print(f"look stream: start failed: {type(exc).__name__}: {exc}", flush=True)
    # 启动清扫：上一进程死在录制收割（视频编码）中途的包，manifest 会永久
    # 滞留 recording/finalizing——此刻本进程刚起、必然无活 run，滞留态即中断态。
    # 收尾队列化（2026-09-16）：finalizing 的包重排收尾队列（重启不丢收尾），
    # recording 的包（收割从未开始）如实改写 error。
    sweep = recordings.sweep_interrupted_recordings()
    if sweep.get("requeued"):
        print(f"recordings sweep: {len(sweep['requeued'])} interrupted "
              f"package(s) requeued for finalize: "
              f"{', '.join(sweep['requeued'])}", flush=True)
    if sweep.get("interrupted"):
        print(f"recordings sweep: {len(sweep['interrupted'])} interrupted "
              f"package(s) marked error: "
              f"{', '.join(sweep['interrupted'])}", flush=True)
    # 本实例尚未接收任务；遗留 running 均是上一实例的中断任务。
    # 立即写停止哨兵和中断信息，并持久化 coordinator 终态。
    try:
        stale_runs = sweep_stale_running_runs()
        if stale_runs:
            print(f"runs sweep: {len(stale_runs)} stale running run(s) "
                  f"marked finished: {', '.join(stale_runs[:10])}"
                  + (" ..." if len(stale_runs) > 10 else ""), flush=True)
    except Exception as exc:  # noqa: BLE001 - 清扫失败绝不影响控制面
        print(f"runs sweep failed: {type(exc).__name__}: {exc}", flush=True)
    # 磁盘水位（2026-09-15 factory：14437 磁盘 94% / 14434 89%，收尾 IO 与
    # swap 被拖死是全天卡顿的帮凶）：启动时检查一次，之后每次收尾完成自动
    # 复查（recordings._watermark_check_async）。策略保守：只删可再生物
    # （下载 zip → 已上云 tar），终态且超过保留期的包才动，整包删除默认关。
    try:
        recordings._watermark_check_async()
    except Exception:  # noqa: BLE001 - 诊断设施失败绝不影响控制面
        pass
    # 宿主压力采样（2026-09-11 卡顿归因）：每 1 s 一行 PSI/load/进程数进
    # <RUNS_ROOT>/psi.jsonl，与 run 的 cycle 台账按时间轴对账——「收尾编码是否
    # 与活动 run 重叠」有宿主侧第二条独立证据（manifest 的 finalize_gate 是
    # 第一条）。CEREBELLUM_PSI_SAMPLE_S=0 关闭。
    try:
        import host_psi  # noqa: E402
        if host_psi.start_sampler(
                runs_root=RUNS_ROOT, active_task=_active_task_id) is not None:
            print(f"[psi] host pressure sampler -> {host_psi.sampler_path(RUNS_ROOT)}",
                  flush=True)
    except Exception as exc:  # noqa: BLE001 - 诊断设施失败绝不影响控制面
        print(f"[psi] sampler start failed: {type(exc).__name__}: {exc}",
              flush=True)
    _start_heartbeat_thread()
    from cpu_accounting import cpu_scope
    from cerebellum_robot.rap_rpc_metrics import set_cpu_meter

    set_cpu_meter(lambda: cpu_scope("rap_client"))
    # 插件包**先**起（同步）：系统监视的实现就在 plugins/host_monitor 里，平台要
    # 先把 probe 注进去再装载。插件失败只打日志（与 host_psi 同防护原则）。
    extensions = None
    try:
        registry = _plugins_registry()
        registry.set_context("host_monitor", probe=_sysmon_probe)
        # Reuse the boot registry: the profile was assembled exactly once
        # before System0Registry captured its provider view.  Plugins, the
        # shadow service, watchers and MCP share this snapshot; no refresh.
        extensions = extension_registry()
        if _extension_profile_is_unified():
            manifests = list(extensions.telemetry_manifests())
        else:
            # Legacy compatibility: keep the same manifest set (including
            # explicitly disabled entries) and the same ROS/SDK host filter.
            manifests = [
                m for m in extensions.telemetry_manifests(enabled_only=False)
                if not (m.raw.get("requires") or {}).get("ros")
                and not (m.raw.get("requires") or {}).get("sdk")]
        started = registry.start_enabled(background=False, manifests=manifests)
        for name, status in started.items():
            extensions.set_status("telemetry", name, status)
        print(f"[plugins] start: {started} "
              f"profile={extensions.profile_source}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[plugins] start failed: {type(exc).__name__}: {exc}",
              flush=True)
    # 影子 Watcher：只有显式 profile 才装载（独立命名空间，不进入插件扫描）；
    # profile/插件错误只记录诊断，绝不阻断平台启动。统一 profile 设置时它是
    # 唯一选择入口，旧的 CEREBELLUM_SHADOW_WATCHER_PROFILE 被明确忽略。
    # start/stop 可重复：stop 清理快照与在飞子进程，下一次 boot 会重新拉起采样。
    try:
        if extensions is None:
            extensions = extension_registry()
        service = _shadow_watchers_service(extensions)
        if service is not None:
            service.start()
            for item in service.payload().get("plugins", []):
                extensions.set_status(
                    "shadow-watcher", str(item.get("id") or ""),
                    str(item.get("status") or "unknown"),
                    detail=item.get("error"))
            print(f"[shadow-watchers] profile={service.profile.source} "
                  f"enabled={service.enabled} started={service.started} "
                  f"plugins={len(service.payload().get('plugins', []))}",
                  flush=True)
        else:
            for spec in extensions.selected("shadow-watcher"):
                extensions.set_status("shadow-watcher", spec.id, "idle")
    except Exception as exc:  # noqa: BLE001 - optional family must never block boot
        print(f"[shadow-watchers] start failed: {type(exc).__name__}: {exc}",
              flush=True)
    # 标准 bag 上传队列 worker（持久化队列 + 指数退避重试 + 断点续传）：随平台
    # 常驻；没配上传目的地的部署队列为空，空转零成本。失败只打日志。
    global _upload_queue_stop
    try:
        import upload_queue as _upload_queue
        _upload_queue_stop = threading.Event()
        _background_thread(
            target=_upload_queue.default_queue().run_worker,
            args=(_upload_queue_stop,), name="upload-queue",
            daemon=True).start()
        print("[upload-queue] worker started (retry/backoff, 5s tick)",
              flush=True)
    except Exception as exc:  # noqa: BLE001 - 上传设施失败绝不影响控制面
        print(f"[upload-queue] start failed: {type(exc).__name__}: {exc}",
              flush=True)
    # 人效账本补报（episode_stats）：启动时把账本里上次没报成的行补发给
    # 云端（未配置上报目的地时零值返回）。后台线程一轮即回，绝不阻塞启动。
    try:
        import episode_stats
        def _resend_once():
            result = episode_stats.resend_pending()
            if result.get("reported") or result.get("failed"):
                print(f"[episode-stats] startup resend: {result}", flush=True)
        _background_thread(target=_resend_once, name="episode-stats-resend",
                         daemon=True).start()
    except Exception as exc:  # noqa: BLE001 - 记账设施失败绝不影响控制面
        print(f"[episode-stats] resend start failed: {type(exc).__name__}: {exc}",
              flush=True)
    # 收尾队列 worker（收尾队列化 2026-09-16）：run 线程只做秒级 collect，
    # 编码/zip/tar 导出由这里的 worker 后台推进（重启不丢，sweep 已重排）。
    # provider 注入在起 worker 之前——drain 时读取（见 finalize_queue 文档）。
    global _finalize_queue_stop
    try:
        import finalize_queue
        finalize_queue.set_idle_probe(_launch_idle_s)
        recordings.set_download_idle_probe(_launch_idle_s)
        finalize_queue.set_takeover_summary(_takeover_audit_summary)
        workers = max(1, int(str(os.environ.get(
            "CEREBELLUM_FINALIZE_QUEUE_WORKERS", "1")).strip() or "1"))
        _finalize_queue_stop = threading.Event()
        for n in range(workers):
            _background_thread(
                target=finalize_queue.default_queue().run_worker,
                args=(_finalize_queue_stop,), daemon=True,
                name="finalize-queue" if n == 0 else f"finalize-queue-{n + 1}"
            ).start()
        import bag_export_queue
        _background_thread(target=bag_export_queue.run_worker,
                           args=(_finalize_queue_stop, _launch_idle_s), daemon=True,
                           name="standard-bag-export").start()
        print(f"[finalize-queue] worker started ({workers} worker(s), 5s tick)",
              flush=True)
    except Exception as exc:  # noqa: BLE001 - 收尾设施失败绝不影响控制面
        print(f"[finalize-queue] start failed: {type(exc).__name__}: {exc}",
              flush=True)
    # 系统监视采样（/system/monitor/* 后端）：优先复用 host_monitor 插件实例
    # （start 幂等，已起则 no-op）；插件缺席时退回平台自建，监视器不缺席。
    try:
        _sysmon_instance().start()
        print("[sysmon] sampler started (1Hz, window 6h)", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[sysmon] sampler start failed: {type(exc).__name__}: {exc}",
              flush=True)


def stop_background_services():
    from action_models import rap as application_rap
    application_rap.stop()
    global _observation_service, _command_service, _media_relay
    try:
        motion_prewarm.stop()
    except Exception as exc:  # noqa: BLE001 - shutdown must still proceed
        print(f"[motion-prewarm] stop failed: {type(exc).__name__}: {exc}",
              flush=True)
    _teleop_stop("platform shutdown")
    _system0_inputs.close()
    _control_stream.stop()
    _state_projector.stop()
    """Stop workers before releasing the resident Client process."""
    global _background_started, _extension_registry, _mcp_toolset_lookup
    _background_stop.set()
    for stop in (_upload_queue_stop, _finalize_queue_stop):
        if stop is not None:
            stop.set()
    for thread in _background_threads:
        thread.join(timeout=1.0)
    _background_threads.clear()
    _stop_shadow_watchers()
    if _plugins is not None:
        _plugins.stop_all()
    if _sysmon is not None:
        _sysmon.stop()
    # Drop the boot registry so a later start rebuilds selection from the
    # current env and no stale status survives cleanup.
    _extension_registry = None
    _mcp_toolset_lookup = None
    _background_started = False
    if _command_service is not None:
        _command_service.close()
        _command_service = None
    if _media_relay is not None:
        _media_relay.close()
        _media_relay = None
    if _observation_service is not None:
        _observation_service.close()
        _observation_service = None
