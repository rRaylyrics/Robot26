#!/usr/bin/env python3
"""Small, dependency-free control-plane contract shared by HTTP and CLI.

The platform historically exposed one endpoint per concern (``/settings``,
``/system0``, ``/vla/backends`` ...).  That is useful for the WebUI, but makes a
brain/MCP/CLI caller duplicate routing and, more importantly, gives concurrent
configuration edits no common ownership rule.  This module owns the *protocol*
pieces that must not depend on :mod:`server`:

* the canonical domain names and path-to-domain mapping;
* a process-local lease for configuration edits; and
* a short per-domain guard used by every mutating HTTP route (2026-10 起
  按域串行：不相交域并行，租约安装与在飞台账原子互斥，语义见
  :func:`request_guard`)。

The lease is intentionally process-local.  ``ThreadingHTTPServer`` is the only
writer in the supported deployment, while the per-domain modules retain their
durable file locks.  The response advertises ``scope=process`` so a multi-
process deployment cannot mistake this for a distributed lock.  A lease does
not itself change a setting; it only authorizes/serializes the subsequent
operation.  Omitting a lease keeps old clients compatible: when no lease is
held, one request obtains a transient guard for its duration.

No hardware, network, or server imports live here.  It is consequently safe to
reuse this contract from a CLI, an MCP adapter, or another HTTP front end.
"""

from __future__ import annotations

from contextlib import contextmanager
import re
import json
import os
import threading

from data_sources.data_root import data_path
import tempfile
import time
import uuid

try:  # POSIX deployment (the robot host); keep the module importable on Windows.
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - exercised only on non-POSIX hosts.
    fcntl = None


CONTROL_PLANE_VERSION = 1
LOCK_SCOPE = "process"

# Agent/model mutation policy is intentionally persisted separately from the
# process-local lease.  A restart must not silently re-enable an autonomous
# writer that an operator disabled before the restart.  The path is overridable
# for tests and for installations whose data volume is mounted elsewhere.
_DEFAULT_CONTROL_POLICY_PATH = data_path("control_plane_policy.json")
# Treat an explicitly blank environment value as "unset".  This mirrors the
# platform's other path settings and prevents a malformed ``os.replace(...,
# "")`` on first policy update in minimal/unit environments.
CONTROL_POLICY_PATH = (
    str(
        os.environ.get("CEREBELLUM_CONTROL_POLICY_PATH")
        or os.environ.get("CEREBELLUM_AGENT_POLICY_PATH")
        or _DEFAULT_CONTROL_POLICY_PATH
    ).strip()
    or _DEFAULT_CONTROL_POLICY_PATH
)
CONTROL_POLICY_LOCK_PATH = CONTROL_POLICY_PATH + ".lock"
MODEL_ACTORS = frozenset({"agent", "model", "llm", "brain", "autonomous"})

# Keep these stable: they are part of the JSON contract consumed by the CLI and
# by model-facing adapters.  ``xr`` is the XR-Harness bridge; ``config`` is the
# aggregate read-only view, not a writable domain.
CONFIG_DOMAINS = (
    "settings",
    "watcher",
    "vla",
    "system0",
    "xr",
    "cards",
    "run",
    # 2026-10 RAP 注册机：`rap` 只承载「哪些 RAP 能力投递给 Agent」的投递策略
    # 与 runtime 开关（rap_capabilities.json）。能力本身仍由设备 Describe 拥有。
    "rap",
)
READ_ONLY_DOMAINS = ("config",)
ALL_CONFIG_DOMAINS = tuple(CONFIG_DOMAINS)

# Execution domains are deliberately NOT in CONFIG_DOMAINS: they are not
# configuration, so no lease should serialize them.  The queue and monitor
# operations are in-process state, and the motion-affecting ones take the run
# gate inside :mod:`domains.ops` (exactly like /run).  Keeping the operation
# names here — the protocol module — means the HTTP dispatcher, the CLI, the
# MCP adapter and the documentation all read one list.
EXECUTION_DOMAINS = ("ops", "human")

OPS_READ_OPERATIONS = (
    "health",
    "mail_subscribers",
    "mail_relay",
    "monitor_now",
    "monitor_series",
    "monitor_rpc",
    "upload_queue",
    "finalize_queue",
    "recordings",
    "env_paths",
)

OPS_WRITE_OPERATIONS = (
    "mail_subscribe",
    "mail_unsubscribe",
    "mail_subscriber_enable",
    "upload_drain",
    "upload_pause",
    "upload_resume",
    "upload_cancel",
    "upload_hold",
    "upload_discard",
    "finalize_drain",
    "finalize_pause",
    "finalize_resume",
    "finalize_requeue",
    "recordings_encode",
    "teleop_start",
    "teleop_stop",
    "teleop_status",
    "hand_eye_start",
    "hand_eye_status",
    "hand_eye_cancel",
    "joint_zero",
    "shutdown",
    "tasks_delete",
    "master_follow",
    "home_judge_calibrate",
    "grounding",
    "grounding_capture",
    "grounding_save",
    "group_close",
    "replay_axis",
    # 抓夹零点校准（2026-10）：此前只有 POST /gripper-zero/calibrate 一个入口，
    # MCP 侧只能靠专用工具单开口；接进 ops 域后 motion_action 等统一入口可达。
    "gripper_zero",
)

OPS_OPERATIONS = tuple(sorted(set(OPS_READ_OPERATIONS) | set(OPS_WRITE_OPERATIONS)))

#: Human judgement decides the active run outcome, so these are run-domain
#: operations that happen to arrive through their own dispatch name.
HUMAN_OPERATIONS = (
    "verdict",
    "assist",
    "correction",
    "hold",
    "takeover_hold",
    "takeover_reason",
    "dialog",
)

DEFAULT_LOCK_TTL_S = 120.0
MIN_LOCK_TTL_S = 5.0
MAX_LOCK_TTL_S = 3600.0
OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")


class ControlPlaneError(ValueError):
    """A protocol error with an HTTP-friendly status and machine code."""

    def __init__(self, message: str, *, status: int = 400, code: str = "invalid"):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)

    def payload(self) -> dict:
        return {
            "ok": False,
            "error": str(self),
            "code": self.code,
            "control_plane_version": CONTROL_PLANE_VERSION,
        }


class LockBusy(ControlPlaneError):
    def __init__(self, state: dict):
        super().__init__(
            f"配置锁已被 {state.get('owner') or '另一会话'} 持有",
            status=423,
            code="config_locked",
        )
        self.state = state

    def payload(self) -> dict:
        body = super().payload()
        # Never disclose another owner's token.  The owner/scope/expiry are
        # enough for a UI to explain why its edit was refused.
        body["lock"] = public_lock(self.state, include_token=False)
        return body


class LockTokenError(ControlPlaneError):
    def __init__(self, message: str = "配置锁 token 无效或已过期"):
        super().__init__(message, status=409, code="invalid_lock_token")


class InFlightBusy(ControlPlaneError):
    """租约安装与在飞写请求赛跑（423）：按域串行化后，租约只在在飞台账为空
    时安装，与「旧全局串行 = 请求在飞期间无人能装租约」同一保证。调用方
    （CLI/MCP/大脑）按既有 LockBusy 分支一样退避重试即可。"""

    def __init__(self, domains: dict[str, int]):
        busy = ",".join(sorted(domains)) or "?"
        super().__init__(
            f"有写请求正在执行中（{busy}），租约无法此刻安装，请稍后重试",
            status=423,
            code="request_inflight",
        )
        self.domains = dict(domains)


class AgentMutationLocked(ControlPlaneError):
    """The operator policy currently blocks model/agent-originated writes."""

    def __init__(self, policy: dict | None = None):
        super().__init__(
            "当前已锁定模型/Agent 写操作，请由操作员解锁后重试",
            status=423,
            code="agent_mutation_locked",
        )
        self.policy = dict(policy or {})

    def payload(self) -> dict:
        body = super().payload()
        body["policy"] = public_policy(self.policy)
        return body


_LOCK_CONDITION = threading.Condition(threading.RLock())
_LOCK_STATE: dict | None = None
_POLICY_LOCK = threading.RLock()

# ── 请求闸门的按域串行（2026-10 「接管卡住时，完成/暂停/终止全卡死」修复）─────
# 历史行为：request_guard 的 yield 全程持有 _LOCK_CONDITION——所有 mutating
# 请求跨域串行。一次秒级的接管交接链（厂商 ROS2 服务回环）会把之后所有
# 写请求（暂停/完成/终止/设置…）排队到它结束；25s 的抓夹校准同理。
# 新行为：互不重叠的域各自串行（同域锁，按 normalize_domains 的固定序加锁，
# AB-BA 不可能），跨域并行；租约语义不变——「检查与执行关于租约原子」由
# in-flight 台账保住：请求在 _LOCK_CONDITION 下检查+登记一气呵成，租约安装
# 只在在飞台账为空时落地，与旧实现「yield 期间无人能装租约」严格等价。
_DOMAIN_LOCKS: dict[str, threading.RLock] = {}
_DOMAIN_INFLIGHT: dict[str, int] = {}


def _domain_lock(domain: str) -> threading.RLock:
    """取域锁（调用方须持 _LOCK_CONDITION）。"""
    lock = _DOMAIN_LOCKS.get(domain)
    if lock is None:
        lock = threading.RLock()
        _DOMAIN_LOCKS[domain] = lock
    return lock


def inflight_domains() -> dict[str, int]:
    """在飞写请求台账的只读拷贝（测试与排障视图用）。"""
    with _LOCK_CONDITION:
        return {domain: count for domain, count in _DOMAIN_INFLIGHT.items() if count > 0}
_DEFAULT_POLICY = {
    "agent_mutations_locked": False,
    "updated_at": None,
    "updated_by": None,
}


def _now() -> float:
    return time.time()


def _expire_locked(now: float | None = None) -> None:
    global _LOCK_STATE
    if _LOCK_STATE is not None and float(_LOCK_STATE.get("expires_at", 0.0)) <= (
        _now() if now is None else now
    ):
        _LOCK_STATE = None
        _LOCK_CONDITION.notify_all()


def normalize_owner(owner) -> str:
    value = str(owner or "").strip()
    if not value:
        raise ControlPlaneError("owner 不能为空", code="invalid_owner")
    if not OWNER_RE.fullmatch(value):
        raise ControlPlaneError(
            "owner 只允许字母数字及 . _ : @ / -（≤128 字符）",
            code="invalid_owner",
        )
    return value


def normalize_domains(domains) -> tuple[str, ...]:
    """Normalize a domain list; ``None``/``all`` means every writable domain."""
    if domains in (None, "", "all", "*"):
        return ALL_CONFIG_DOMAINS
    if isinstance(domains, str):
        values = [part.strip().lower() for part in domains.split(",")]
    elif isinstance(domains, (list, tuple, set)):
        values = [str(part).strip().lower() for part in domains]
    else:
        raise ControlPlaneError("domains 必须是逗号分隔字符串或数组", code="invalid_domains")
    values = [value for value in values if value]
    if not values:
        return ALL_CONFIG_DOMAINS
    if "all" in values or "*" in values:
        return ALL_CONFIG_DOMAINS
    unknown = sorted(set(values) - set(CONFIG_DOMAINS))
    if unknown:
        raise ControlPlaneError(
            "未知控制面域：" + ", ".join(unknown), code="invalid_domains"
        )
    return tuple(value for value in CONFIG_DOMAINS if value in values)


def normalize_ttl(ttl_s) -> float:
    if ttl_s in (None, ""):
        return DEFAULT_LOCK_TTL_S
    try:
        value = float(ttl_s)
    except (TypeError, ValueError) as exc:
        raise ControlPlaneError("ttl_s 必须是数字", code="invalid_ttl") from exc
    if value != value or value in (float("inf"), float("-inf")):
        raise ControlPlaneError("ttl_s 必须是有限数字", code="invalid_ttl")
    if not MIN_LOCK_TTL_S <= value <= MAX_LOCK_TTL_S:
        raise ControlPlaneError(
            f"ttl_s 必须在 [{MIN_LOCK_TTL_S:g}, {MAX_LOCK_TTL_S:g}]",
            code="invalid_ttl",
        )
    return round(value, 3)


def _state_copy(state: dict | None = None) -> dict | None:
    source = _LOCK_STATE if state is None else state
    return dict(source) if isinstance(source, dict) else None


def normalize_actor(actor) -> str:
    """Normalize the caller class carried by ``X-Control-Actor``.

    Actor is deliberately not an authentication credential; it is an
    auditable policy signal.  Unknown labels remain intact and are treated as
    operator/human callers, while the small model set below is denied when the
    operator policy is enabled.  Prefix forms such as ``agent:planner`` and
    ``brain/run-17`` are accepted by :func:`is_model_actor`.
    """
    return str(actor or "").strip().lower()[:128]


def is_model_actor(actor) -> bool:
    value = normalize_actor(actor)
    if not value:
        # Backward compatibility: old clients did not send an actor and are
        # considered operator-originated writes.
        return False
    parts = [part for part in re.split(r"[:/\\._-]", value) if part]
    return value in MODEL_ACTORS or any(part in MODEL_ACTORS for part in parts)


def _policy_default() -> dict:
    return dict(_DEFAULT_POLICY)


def _policy_file_lock():
    """Best-effort cross-process lock for the small policy JSON file."""
    class _Noop:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    if fcntl is None:
        return _Noop()
    # Derive the sidecar path at call time: tests and embedded deployments
    # commonly rebind ``CONTROL_POLICY_PATH`` after import.
    lock_path = str(CONTROL_POLICY_PATH) + ".lock"
    directory = os.path.dirname(lock_path) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        handle = open(lock_path, "a+", encoding="utf-8")
    except OSError:
        return _Noop()

    class _FileLock:
        def __enter__(self):
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except OSError:
                pass
            return self

        def __exit__(self, *_args):
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                handle.close()
            except OSError:
                pass
            return False

    return _FileLock()


def _read_policy_file() -> dict:
    try:
        with open(CONTROL_POLICY_PATH, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError, TypeError):
        return _policy_default()
    if not isinstance(raw, dict):
        return _policy_default()
    return {
        "agent_mutations_locked": bool(raw.get("agent_mutations_locked", False)),
        "updated_at": raw.get("updated_at"),
        "updated_by": (
            str(raw.get("updated_by") or "").strip() or None
        ),
    }


def public_policy(policy: dict | None = None) -> dict:
    """Return the stable, non-secret policy view.

    ``policy`` can be supplied by an exception that already captured a file
    snapshot; otherwise the durable file is read.  No opaque lease token or
    credential is part of this object.
    """
    if policy is None:
        policy = get_policy()
    value = dict(policy or {})
    updated_at = value.get("updated_at")
    # Preserve a numeric timestamp when present, but tolerate old/manual files
    # containing an ISO string so policy discovery never turns into a 500.
    if isinstance(updated_at, bool):
        updated_at = None
    return {
        "agent_mutations_locked": bool(value.get("agent_mutations_locked", False)),
        "updated_at": updated_at,
        "updated_by": str(value.get("updated_by") or "").strip() or None,
    }


def get_policy() -> dict:
    """Read the persistent agent mutation policy (missing file = unlocked)."""
    with _POLICY_LOCK:
        with _policy_file_lock():
            return public_policy(_read_policy_file())


def set_policy(agent_mutations_locked=None, *, updated_by=None) -> dict:
    """Persist the agent mutation policy atomically and return its public view.

    ``None`` means keep the current flag.  The caller (HTTP server) is
    responsible for checking that the actor is an operator; this primitive is
    intentionally reusable by a trusted local CLI/bootstrap script.
    """
    with _POLICY_LOCK:
        with _policy_file_lock():
            current = _read_policy_file()
            if agent_mutations_locked is None:
                locked = bool(current.get("agent_mutations_locked", False))
            elif isinstance(agent_mutations_locked, bool):
                locked = agent_mutations_locked
            else:
                raise ControlPlaneError(
                    "agent_mutations_locked 必须是布尔值",
                    code="invalid_policy",
                )
            by = normalize_actor(updated_by) or "operator"
            value = {
                "agent_mutations_locked": locked,
                "updated_at": int(time.time() * 1000),
                "updated_by": by,
            }
            directory = os.path.dirname(CONTROL_POLICY_PATH) or "."
            os.makedirs(directory, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix=".control-policy-",
                suffix=".tmp",
                dir=directory,
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.chmod(temporary, 0o600)
                except OSError:
                    pass
                os.replace(temporary, CONTROL_POLICY_PATH)
            finally:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
            return public_policy(value)


def agent_mutations_locked() -> bool:
    return bool(get_policy().get("agent_mutations_locked"))


def ensure_actor_allowed(actor=None, *, safety=False) -> None:
    """Raise 423 when a model actor attempts a blocked mutation."""
    if safety or not is_model_actor(actor):
        return
    policy = get_policy()
    if policy.get("agent_mutations_locked"):
        raise AgentMutationLocked(policy)


def public_lock(state: dict | None = None, *, include_token: bool = True) -> dict:
    """Return a stable lock view suitable for JSON responses."""
    with _LOCK_CONDITION:
        _expire_locked()
        value = _state_copy(state)
    if value is None:
        return {
            "locked": False,
            "scope": LOCK_SCOPE,
            "domains": [],
            "owner": None,
            "actor": None,
            "token": None,
            "acquired_at_unix_ms": None,
            "expires_at_unix_ms": None,
            "ttl_s": None,
        }
    out = {
        "locked": True,
        "scope": LOCK_SCOPE,
        "domains": list(value.get("domains") or []),
        "owner": value.get("owner"),
        "actor": normalize_actor(value.get("actor")) or None,
        "acquired_at_unix_ms": int(float(value["acquired_at"]) * 1000),
        "expires_at_unix_ms": int(float(value["expires_at"]) * 1000),
        "ttl_s": round(max(0.0, float(value["expires_at"]) - _now()), 3),
    }
    out["token"] = value.get("token") if include_token else None
    return out


def lock_snapshot() -> dict:
    return public_lock()


def acquire_lock(owner, domains=None, ttl_s=None, *, token=None, actor=None) -> dict:
    """Acquire a lease, returning its public state including the token.

    Repeating an acquire from the same owner with its current token is an
    idempotent renewal.  A different owner receives 423 rather than silently
    stealing the lease.  Tokens are opaque UUIDs and never persisted to disk.
    """
    owner = normalize_owner(owner)
    actor = normalize_actor(actor) or "operator"
    ensure_actor_allowed(actor)
    normalized = normalize_domains(domains)
    ttl = normalize_ttl(ttl_s)
    now = _now()
    global _LOCK_STATE
    with _LOCK_CONDITION:
        _expire_locked(now)
        current = _state_copy()
        if current is not None:
            same = current.get("owner") == owner and token and token == current.get("token")
            if not same:
                raise LockBusy(current)
            # A same-owner acquire may narrow or widen the lease explicitly.
            current["domains"] = list(normalized)
            current["actor"] = actor
            current["expires_at"] = now + ttl
            current["renewed_at"] = now
            _LOCK_STATE = current
            return public_lock(current, include_token=True)
        # 无租约时：必须在没有任何在飞写请求的空窗安装——registered 台账与
        # request_guard 的检查在同一 Condition 下原子，等价于旧全局串行
        # 「请求在飞期间无人能装租约」的保证；台账非空 → 423 拒绝（租约
        # 调用方按既有 LockBusy 分支退避重试）。
        busy = {domain: count for domain, count in _DOMAIN_INFLIGHT.items() if count > 0}
        if busy:
            raise InFlightBusy(busy)
        value = {
            "owner": owner,
            "actor": actor,
            "token": str(token or uuid.uuid4().hex),
            "domains": list(normalized),
            "acquired_at": now,
            "renewed_at": now,
            "expires_at": now + ttl,
        }
        _LOCK_STATE = value
        return public_lock(value, include_token=True)


def renew_lock(token, ttl_s=None, *, owner=None, actor=None) -> dict:
    ensure_actor_allowed(actor)
    token = str(token or "").strip()
    if not token:
        raise LockTokenError()
    if owner is not None:
        owner = normalize_owner(owner)
    ttl = normalize_ttl(ttl_s)
    now = _now()
    global _LOCK_STATE
    with _LOCK_CONDITION:
        _expire_locked(now)
        current = _state_copy()
        if current is None or current.get("token") != token or (
            owner is not None and current.get("owner") != owner
        ):
            raise LockTokenError()
        current["expires_at"] = now + ttl
        current["renewed_at"] = now
        _LOCK_STATE = current
        return public_lock(current, include_token=True)


def release_lock(token, *, owner=None, force=False, actor=None) -> dict:
    ensure_actor_allowed(actor)
    token = str(token or "").strip()
    if owner is not None:
        owner = normalize_owner(owner)
    global _LOCK_STATE
    with _LOCK_CONDITION:
        _expire_locked()
        current = _state_copy()
        if current is None:
            return public_lock(None, include_token=True)
        authorized = force or (
            token and token == current.get("token") and
            (owner is None or owner == current.get("owner"))
        )
        if not authorized:
            raise LockTokenError("只能由持有者释放配置锁")
        _LOCK_STATE = None
        _LOCK_CONDITION.notify_all()
        return public_lock(None, include_token=True)


def _token_from(token=None, owner=None) -> tuple[str, str]:
    return str(token or "").strip(), str(owner or "").strip()


def _domains_cover(requested, held) -> bool:
    """Whether a lease covers every domain touched by an operation."""
    return set(requested or ALL_CONFIG_DOMAINS).issubset(
        set(held or ALL_CONFIG_DOMAINS)
    )


@contextmanager
def request_guard(domains, *, token=None, owner=None, actor=None, safety=False,
                  require_lease=False, serialize=True):
    """Serialize one mutating request **per touched domain** and enforce any
    outstanding lease.

    ``safety=True`` is reserved for emergency stop-like operations: they still
    serialize with other requests of their domains, but are never blocked by
    somebody else's configuration lease.  A missing persistent lease is
    intentionally allowed for backward compatibility; the context itself is
    the transient lock.

    ``serialize=False`` is for commands that control an in-flight action
    (stop/cancel/pause/resume). It retains actor/lease validation and in-flight
    registration, but does not queue behind the action's domain mutex. Only
    internal control handlers may select this mode; normal writes serialize.

    2026-10 按域串行改造（domain locks + in-flight 台账）：旧实现把整个 yield
    裹在 _LOCK_CONDITION 里——所有 mutating 请求跨域串行，一条秒级厂商交接链
    会饿死全站按钮（接管链卡住时「完成/暂停/终止」集体排队秒到十几秒）。
    现在：
      1. 租约/actor 检查与 in-flight 登记在 _LOCK_CONDITION 下原子完成——
         「检查与执行关于租约安装原子」的不变量不变（等价于旧实现的
         check-then-yield）；
      2. 之后离开 Condition，按 normalize_domains 的固定全局序加各域自旋锁
         （sorted by CONFIG_DOMAINS 顺序，AB-BA 不可能）再执行——同域请求
         仍然严格串行（/takeover 不会撞 /takeover，/run 不会撞 /run），
         不相交域并行（接管链再慢，/settings、/system0、别的域照常到达）；
      3. 租约安装（acquire_lock）在台账非空时拒绝（InFlightBusy）——与旧
         实现「请求在飞期间没人能装租约」同一保证，反过来请求在租约外也
         永远不会被租约安装插队。
    """
    requested = normalize_domains(domains)
    if (os.environ.get("XR_EX001_CLIENT_URL", "").strip() and not safety
            and ("run" in requested or "system0" in requested)):
        raise ControlPlaneError(
            "This folding profile uses the official EX001 Client for robot control",
            status=409, code="ex001_client_owns_execution",
        )
    supplied_token, supplied_owner = _token_from(token, owner)
    with _LOCK_CONDITION:
        _expire_locked()
        ensure_actor_allowed(actor, safety=safety)
        current = _state_copy()
        if require_lease:
            # Callers that present an explicit lease token (for example the
            # agent-surface multi-change write) must prove that token is live,
            # belongs to the supplied owner (when one is given) and covers every
            # domain this request will touch.  A missing lock is an error too:
            # the legacy "no lease = transient guard" fallback is only for
            # callers that did not claim ownership.
            authorized = bool(
                current is not None and supplied_token and
                supplied_token == current.get("token") and
                (not supplied_owner or supplied_owner == current.get("owner")) and
                _domains_cover(requested, current.get("domains"))
            )
            if not authorized:
                raise LockTokenError(
                    "配置锁 token 无效、已过期、owner 不匹配或域范围不足"
                )
        elif current is not None and not safety:
            authorized = (
                supplied_token and supplied_token == current.get("token") and
                (not supplied_owner or supplied_owner == current.get("owner")) and
                _domains_cover(requested, current.get("domains"))
            )
            if not authorized:
                raise LockBusy(current)
        locks = [_domain_lock(domain) for domain in requested] if serialize else []
        for domain in requested:
            _DOMAIN_INFLIGHT[domain] = _DOMAIN_INFLIGHT.get(domain, 0) + 1
    # 域锁在 Condition 之外获取：慢 handler 期间 Condition 保持可用（租约
    # 读口、其它域的登记/释放不被拖住）。固定全局序加锁 => 无 AB-BA。
    acquired: list[threading.RLock] = []
    try:
        for lock in locks:
            lock.acquire()
            acquired.append(lock)
    except BaseException:
        for lock in reversed(acquired):
            lock.release()
        with _LOCK_CONDITION:
            for domain in requested:
                remaining = _DOMAIN_INFLIGHT.get(domain, 0) - 1
                if remaining > 0:
                    _DOMAIN_INFLIGHT[domain] = remaining
                else:
                    _DOMAIN_INFLIGHT.pop(domain, None)
            _LOCK_CONDITION.notify_all()
        raise
    try:
        yield
    finally:
        for lock in reversed(locks):
            lock.release()
        with _LOCK_CONDITION:
            for domain in requested:
                remaining = _DOMAIN_INFLIGHT.get(domain, 0) - 1
                if remaining > 0:
                    _DOMAIN_INFLIGHT[domain] = remaining
                else:
                    _DOMAIN_INFLIGHT.pop(domain, None)
            _LOCK_CONDITION.notify_all()


def path_domains(path: str) -> tuple[str, ...]:
    """Map a legacy HTTP path to the domains whose state it mutates.

    An empty tuple means read-only or control-plane lock plumbing and therefore
    should not be wrapped by the generic HTTP guard.
    """
    value = str(path or "").split("?", 1)[0].rstrip("/") or "/"
    # Resource-shaped v1 run endpoints use the same run lease as their legacy
    # counterparts.  Keep this mapping here so the generic HTTP guard cannot
    # accidentally treat a canonical write as an unguarded path.
    # GET/POST observe is a read-only camera path.  Do not put its potentially
    # slow image capture behind the run mutation lease; all other run routes
    # retain the conservative legacy run domain mapping.
    if re.fullmatch(r"/api/v1/runs/[^/]+/observe", value):
        return ()
    if value.startswith("/api/v1/runs"):
        return ("run",)
    if value == "/settings" or value in {
        "/plan-draft", "/ui-prefs", "/api/v1/config",
    }:
        return ("settings",)
    if value == "/watcher-tasks":
        return ("watcher",)
    if value.startswith("/vla/backends"):
        return ("vla",)
    if value == "/system0/rap/action":
        return ("system0", "run")
    if value in {"/system0", "/system0/configure", "/system0/refresh", "/system0/inputs/remove", "/master_follow"}:
        return ("system0",)
    if value == "/xr-harness":
        return ("xr",)
    if value in {"/cards/validate", "/cards/suggest-title", "/cards/assist"}:
        return ()
    if value == "/cards" or value.startswith("/cards/"):
        # Card installation can touch watcher/VLA/System 0/settings together;
        # require a lease that explicitly covers all config domains.
        return ALL_CONFIG_DOMAINS
    # Runtime/task-history mutations.  The plan, takeover, human-review,
    # grounding, audio, mail and group routes all affect the active run's
    # evidence or state and therefore share the ``run`` lease.  Read-only
    # status variants (for example ``/calibrate/hand-eye/status`` and GET
    # routes, which never call this mapper) are intentionally left out below.
    if (value in {
            "/run", "/pause", "/resume", "/terminate", "/takeover",
            "/takeover/hold", "/takeover/reason", "/takeover/replay-axis",
            "/hold", "/verdict", "/correction", "/human-assist",
            "/human-dialog", "/joint_zero", "/shutdown", "/plan", "/queue",
            "/runtime",
            "/asr", "/asr/marker", "/groundings/capture", "/mail",
        }
        or (value.startswith("/tasks/") and value.endswith("/plan"))
        or (value.startswith("/tasks/") and value.endswith("/runtime"))
        or (value.startswith("/asr/stream/") and value != "/asr/stream")
        or (value.startswith("/groundings/") and value != "/groundings/capture")
        or (value.startswith("/groups/") and value.endswith("/close"))
        or (value.startswith("/recordings/") and
            value.endswith(("/vendor_bag/upload", "/vendor_bag/delete")))):
        return ("run",)
    if value == "/tasks/delete":
        # Deleting history removes both card-linked metadata and run evidence;
        # require a lease covering both domains (normalize_domains preserves
        # the canonical cards,run order).
        return ("cards", "run")
    # Hand-eye calibration starts/cancels a physical calibration workflow and
    # writes its manifest.  ``.../status`` is deliberately read-only.
    if value.startswith("/calibrate/hand-eye/") and value.rsplit("/", 1)[-1] in {
        "start", "cancel",
    }:
        return ("system0",)
    # 抓夹零点校准同为实体校准工作流（厂商 auto-zero 全程 ~20s，夹爪会被压
    # 上硬止点）——run 持有租约期间（锁域不含 system0）必须被拒。
    if value == "/gripper-zero/calibrate":
        return ("system0",)
    # STOP is handled as a safety operation by the server and remains outside
    # normal lease ownership, but the domain is useful for introspection.
    if value == "/stop":
        return ("run",)
    return ()


def protocol_payload() -> dict:
    """Static description for clients that need to discover the contract."""
    return {
        "control_plane_version": CONTROL_PLANE_VERSION,
        "scope": LOCK_SCOPE,
        "domains": list(CONFIG_DOMAINS),
        "read_only_domains": list(READ_ONLY_DOMAINS),
        # The run domain has two task-local carriers in addition to the
        # process controls.  Keep this discoverable here so a generic MCP/CLI
        # caller can use ``POST /control-plane`` without importing server.py
        # or guessing the legacy endpoint names.
        "operations": {
            "run": {
                "read": [
                    "get", "status", "plan", "queue", "runtime",
                ],
                "plan": [
                    "edit", "update", "switch", "append",
                    "replace_pending", "clear_pending", "replace", "remove",
                ],
                "runtime": [
                    "runtime-edit", "runtime-update", "runtime-patch",
                ],
                "controls": [
                    "stop", "pause", "resume", "hold", "terminate",
                    "takeover", "cancel-takeover",
                ],
                "task_id": "required_for_write; omitted means active task",
                "revision": "expected_revision provides compare-and-swap",
                "confirmation": "all unified run writes require payload.confirm=true; stop is safety exception",
            },
            # RAP 注册机与能力转发（2026-10 落地，domains/rap.py）：读操作永不取租约；
            # call/action 的确认态执行在域内走 run 闸；register/dynamic_tools 只落
            # 本地投递策略（rap_capabilities.json），不触碰设备。
            "rap": {
                "read": ["profiles", "describe", "status", "state", "obs"],
                "call": ["call", "action", "motion_action"],
                "registry": ["register", "unregister", "refresh", "dynamic_tools"],
                "locking": "reads never take a lease; a confirmed call/action takes the run gate",
                "confirmation": "call/action execute only with payload.confirm=true; otherwise they return a preview",
                "dynamic_tools": "rap_<capability> MCP tools are derived from Describe; limit + allow/deny live in rap_capabilities.json",
            },
            # ops / human are execution domains, not lease domains: the queues
            # and monitors are in-process state that no configuration lease
            # should serialize, and the motion-affecting operations take the
            # run gate inside the domain (same as /run).
            "ops": {
                "read": list(OPS_READ_OPERATIONS),
                "write": list(OPS_WRITE_OPERATIONS),
                "locking": "reads never take a lease; motion-affecting writes use the run gate",
                "confirmation": "shutdown and joint_zero start require payload.confirm=true",
            },
            "human": {
                "operations": list(HUMAN_OPERATIONS),
                "locking": "verdict/assist decide the active run, so they are run-domain operations",
            },
        },
        # Discoverable but not lease-managed: a client that only reads
        # ``domains`` would otherwise never find the operational surface.
        "execution_domains": list(EXECUTION_DOMAINS),
        "actor": {
            "header": "X-Control-Actor",
            "model_values": sorted(MODEL_ACTORS),
            "missing_means": "operator",
            "policy_endpoint": "/control-plane/policy",
        },
        "policy": {
            "persistent": True,
            "path_env": "CEREBELLUM_CONTROL_POLICY_PATH",
            "fields": ["agent_mutations_locked", "updated_at", "updated_by"],
        },
        "lock": {
            "ttl_s": {
                "default": DEFAULT_LOCK_TTL_S,
                "min": MIN_LOCK_TTL_S,
                "max": MAX_LOCK_TTL_S,
            },
            "headers": ["X-Control-Owner", "X-Control-Lock", "X-Control-Actor"],
            "body_keys": ["owner", "lock_token", "actor", "domains", "ttl_s"],
        },
    }
