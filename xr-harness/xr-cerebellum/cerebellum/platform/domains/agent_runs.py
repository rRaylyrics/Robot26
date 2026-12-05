"""Authenticated goal runs backed by the platform's native plan and motion lifecycle."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import control_plane
import plan
import run_events
from data_sources.registered_targets import RegisteredTargetError, resolve_registered_target
from data_sources.run_source import DeviceSource
from observations.store import ObservationError
from domains.agent_run_planner import Model, PlanningError, plan_goal

PATH = "/api/v1/agent-runs"
ROUTE = re.compile(PATH + r"(?:/(ar-[a-f0-9]{32})(?:/(events|stop))?)?/?")
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,79}")
LOGGER = logging.getLogger(__name__)
MAX_PENDING = 8
MAX_PLAN_AGE_S = 30.0


@dataclass(frozen=True)
class Profile:
    system0_id: str
    token: bytes = field(repr=False)
    planner: Model
    vla_backend: str = ""
    cycles: int = 50
    watcher: Model | None = None
    monitor: Model | None = None
    correction: bool = False


def _model(config):
    if not isinstance(config, dict):
        raise ValueError("model configuration must be an object")
    base_url = str(config.get("base_url") or "").rstrip("/")
    url = urlsplit(base_url)
    name = config.get("model")
    if (url.scheme not in ("http", "https") or not url.hostname or url.username
            or url.password or url.query or url.fragment or not isinstance(name, str)
            or not name.strip()):
        raise ValueError("invalid model URL or name")
    key_env = config.get("api_key_env")
    key = os.environ.get(key_env, "") if key_env else ""
    if key_env and not key:
        raise ValueError("configured model key is missing")
    thinking = config.get("thinking")
    if thinking is not None and type(thinking) is not bool:
        raise ValueError("model thinking must be a boolean")
    return Model(base_url, name.strip(), key, thinking=thinking)


def load_profiles(path):
    config = json.loads(Path(path).read_text(encoding="utf-8"))["profiles"]
    if not isinstance(config, dict) or not config:
        raise ValueError("configure at least one profile")
    profiles = {}
    tokens = set()
    for name, data in config.items():
        if not IDENTIFIER.fullmatch(name) or not isinstance(data, dict):
            raise ValueError("invalid profile")
        system0 = data.get("system0_id")
        token = os.environ.get(data["token_env"], "").encode()
        cycles = data.get("cycles", 50)
        backend = data.get("vla_backend", "")
        correction = data.get("correction", False)
        if (not isinstance(system0, str) or not system0.strip() or len(token) < 16
                or not token.isascii() or any(char <= 32 or char >= 127 for char in token)
                or token in tokens or type(cycles) is not int or not 1 <= cycles <= 1000
                or not isinstance(backend, str) or type(correction) is not bool):
            raise ValueError("invalid target, token or execution options")
        planner = _model(data["planner"])
        watcher = _model(data["watcher"]) if "watcher" in data else None
        monitor = _model(data["monitor"]) if "monitor" in data else None
        if bool(backend.strip()) != bool(watcher) or (correction and watcher is None):
            raise ValueError("execution requires both vla_backend and watcher")
        profiles[name] = Profile(system0.strip(), token, planner, backend.strip().lower(),
                                 cycles, watcher, monitor, correction)
        tokens.add(token)
    return profiles


def _error(code, message, status):
    return {"ok": False, "code": code, "error": message}, status


def _job_error(exc):
    return {"code": exc.code, "message": str(exc), "status": exc.status}


def _parse_rap_address(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 255:
        raise ValueError("invalid RAP address")
    address = value.strip()
    if any(ch.isspace() for ch in address) or any(ch in address for ch in "/?#@"):
        raise ValueError("invalid RAP address")
    parts = urlsplit("//" + address)
    if (not parts.port or not parts.hostname
            or not re.fullmatch(r"[a-zA-Z0-9.:-]+", parts.hostname)):
        raise ValueError("invalid RAP address")
    return address


def _authorized_connection(host, machine_id, address):
    connection = host.SYSTEM0_REGISTRY.connections.get(machine_id) or {}
    if connection.get("motion_addr") != address or connection.get("role", "executor") != "executor":
        return None
    return connection


def _device(host, machine_id):
    if host._system0_execution_id() != machine_id:
        raise PlanningError("target_mismatch", "The profile target is not the current System0 execution device", 409)
    profile = host.SYSTEM0_BY_ID.get(machine_id)
    if not profile:
        raise PlanningError("target_unavailable", "The profile target is unavailable", 503)
    return DeviceSource.capture(machine_id=machine_id, profile=profile,
                                motion_addr=host._system0_motion_addr(machine_id),
                                media_stream_base=(profile.get("media_stream_base")
                                                   or host._system0_media_stream_base(machine_id)))


def _device_pin(source):
    record = source.operation_record()
    return (source.machine_id, source.motion_addr, source.media_stream_base,
            record["pin"]["runtime_id"], json.dumps(record["bindings"], sort_keys=True))


def _episode(source):
    descriptor = source.profile.get("descriptor") or {}
    if not any(device.get("type") == "simulation" for device in descriptor.get("rap_devices", ())):
        return None
    import motion_client
    state = motion_client.stub_raw(source.motion_addr).env_read("GetState")
    episode = state.get("episode_id")
    if (not isinstance(episode, str) or not episode
            or any(state.get(flag) is True for flag in ("done", "terminated", "truncated"))):
        raise PlanningError("scene_episode_unavailable", "An active simulation episode is required", 409)
    return episode


def _run_request(run_id, job, profile, proposal, *, rtc):
    steps = proposal["steps"]
    request = {
        "task_id": run_id, "task": job["goal"],
        "instructions": [item["instruction"] for item in steps],
        "step_meta": [{key: item[key] for key in ("success_condition", "effect")} for item in steps],
        "execution_scheme": "model", "vla_backend": profile.vla_backend, "cycles": profile.cycles,
        "rtc": rtc,
        "watcher_scheme": "link", "watcher_states": ["complete", "error", "mistake"],
        "vlm_base_url": profile.watcher.base_url, "vlm_model": profile.watcher.model,
        "vlm_api_key": profile.watcher.key, "enforce_stop": True,
        "correction": profile.correction, "max_corrections_per_step": 1,
        "link_confirm_n": 2, "link_confirm_window": 3,
        "recording": False, "auto_upload": False, "home_on_stop": False,
        "monitor": "mid_term" if profile.monitor else "none",
    }
    if profile.monitor:
        request.update(monitor_vlm_base_url=profile.monitor.base_url,
                       monitor_vlm_model=profile.monitor.model,
                       monitor_vlm_api_key=profile.monitor.key)
    return request


class AgentRuns:
    def __init__(self, host, profiles, database):
        self.host, self.profiles, self.database = host, profiles, database
        self.lock = threading.Lock()
        self.cancellations = {}
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS agent_runs (
                id TEXT PRIMARY KEY, profile TEXT NOT NULL, idem TEXT NOT NULL,
                fingerprint TEXT NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL,
                UNIQUE(profile, idem))""")
            # Only in-flight planner work is interrupted here. A submitted run
            # is reconciled against native metadata and is never submitted again.
            pending = db.execute(
                "SELECT id, payload FROM agent_runs WHERE state IN ('queued','connecting','planning','submitting','stop_requested')"
            ).fetchall()
            for run_id, raw in pending:
                job = json.loads(raw)
                state = {"submitting": "submission_unknown", "stop_requested": "stop_unconfirmed"
                         }.get(job["state"], "failed")
                self.save(db, run_id, job, state, error={
                    "code": "platform_restarted", "message": "Platform restarted with this request in progress"})
        self.workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agent-run")

    def connect(self):
        return sqlite3.connect(self.database, timeout=5)

    @staticmethod
    def save(db, run_id, job, state, **update):
        at = time.time()
        if job["state"] != state or not job["events"]:
            job["events"].append({"at": at, "kind": state})
        job.update(update, state=state, updated_at=at)
        db.execute("UPDATE agent_runs SET state=?, payload=? WHERE id=?",
                   (state, json.dumps(job, ensure_ascii=False), run_id))

    @staticmethod
    def read(db, run_id):
        row = db.execute("SELECT payload FROM agent_runs WHERE id=?", (run_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def transition(self, run_id, expected, state, **fields):
        with self.lock, closing(self.connect()) as db, db:
            job = self.read(db, run_id)
            if job["state"] in expected:
                self.save(db, run_id, job, state, **fields)
                return True
        return False

    def authorize(self, supplied):
        for name, profile in self.profiles.items():
            if hmac.compare_digest(supplied, b"Bearer " + profile.token):
                return name
        return None

    def create(self, name, key, body):
        required = {"goal", "profile_id", "mode"}
        if (not isinstance(body, dict) or not required <= body.keys()
                or body.keys() - required - {"rap_address", "rtc"}
                or body["profile_id"] != name or body["mode"] not in ("plan_only", "execute")
                or not isinstance(body["goal"], str) or not 1 <= len(body["goal"].strip()) <= 500):
            return _error("invalid_request", "Send goal (1–500 characters), authorized profile_id and mode", 400)
        if not IDENTIFIER.fullmatch(key):
            return _error("invalid_idempotency_key", "A valid Idempotency-Key is required", 400)
        profile = self.profiles[name]
        mode, goal = body["mode"], body["goal"].strip()
        rtc = body.get("rtc")
        if "rtc" in body and type(rtc) is not bool:
            return _error("invalid_rtc", "Send rtc as a JSON boolean", 400)
        if mode == "execute" and profile.watcher is None:
            return _error("execution_disabled", "The profile allows planning only", 403)
        address = None
        fingerprint_parts = [goal, mode]  # Existing clients retain their stored fingerprint.
        if "rap_address" in body:
            try:
                address = _parse_rap_address(body["rap_address"])
            except ValueError:
                return _error("invalid_rap_address", "Send the registered RAP host:port", 400)
            fingerprint_parts.append(address)
        if rtc is not None:
            fingerprint_parts.append({"rtc": rtc})
        fingerprint = hashlib.sha256(json.dumps(fingerprint_parts).encode()).hexdigest()
        key = hashlib.sha256(key.encode()).hexdigest()
        with self.lock, closing(self.connect()) as db:
            with db:
                row = db.execute("SELECT id, fingerprint FROM agent_runs WHERE profile=? AND idem=?",
                                 (name, key)).fetchone()
                if row:
                    if row[1] != fingerprint:
                        return _error("idempotency_conflict", "This key was used for a different request", 409)
                    return self.receipt(row[0]), 202
                if address is not None and not _authorized_connection(
                        self.host, profile.system0_id, address):
                    return _error("rap_address_not_authorized", "RAP address is not registered for this profile", 403)
                if len(self.cancellations) >= MAX_PENDING:
                    return _error("planning_busy", "Visual planning capacity is full", 429)
                run_id = "ar-" + uuid.uuid4().hex
                job = {"profile_id": name, "mode": mode, "goal": goal, "state": "queued",
                       "created_at": time.time(), "events": []}
                if address is not None:
                    job["rap_address"] = address
                if mode == "execute" and rtc is not None:
                    job.update(rtc_requested=rtc, rtc_effective=None)
                db.execute("INSERT INTO agent_runs VALUES (?,?,?,?,?,?)",
                           (run_id, name, key, fingerprint, "queued", "{}"))
                self.save(db, run_id, job, "queued")
            cancel = threading.Event()
            self.cancellations[run_id] = cancel
            with self.host._state_lock:
                stop_epoch = self.host._stop_epoch
            self.workers.submit(self.work, run_id, job, profile, cancel, stop_epoch)
        return self.receipt(run_id), 202

    @staticmethod
    def receipt(run_id):
        return {"ok": True, "run_id": run_id, "status_url": f"{PATH}/{run_id}"}

    def cached_target_profile(self, profile, address):
        """Reuse the registered descriptor when the shared device source is resident."""
        from cerebellum_robot.platform_observations import local_service

        service = local_service()
        cached = self.host.SYSTEM0_BY_ID.get(profile.system0_id) or {}
        if (service is None or cached.get("discovery_error")
                or (cached.get("connection") or {}).get("motion_addr") != address
                or not (cached.get("descriptor") or {}).get("runtime_id")):
            return None
        try:
            sources = service.source_generations(address)
        except ObservationError:
            return None
        return cached if any(capability == "rgb" for _, capability, _ in sources) else None

    def work(self, run_id, job, profile, cancel, stop_epoch):
        target = None
        try:
            address = job.get("rap_address")
            prepare_started = time.monotonic()
            cached = self.cached_target_profile(profile, address) if address else None
            stage = "connecting" if address and cached is None else "planning"
            if not self.transition(run_id, ("queued",), stage):
                return
            if job["mode"] == "execute" and self.host._stop_epoch != stop_epoch:
                raise PlanningError("admission_cancelled", "Run cancelled by platform stop", 409)
            if address:
                if not _authorized_connection(self.host, profile.system0_id, address):
                    raise PlanningError("target_changed", "Registered RAP endpoint changed", 409)
                try:
                    target = resolve_registered_target(
                        self.host.SYSTEM0_REGISTRY, profile.system0_id,
                        expected_address=address, cached_profile=cached)
                except RegisteredTargetError as exc:
                    raise PlanningError(exc.code, exc.message, exc.status) from exc
                if cancel.is_set():
                    return
                source, scene, epochs, frames, captured = self.observe(profile, target=target)
                if not self.transition(
                        run_id, (stage,), "planning",
                        device_connection="reused" if cached is not None else "prepared",
                        device_prepare_ms=round((captured - prepare_started) * 1000, 2)):
                    return
            else:
                source, scene, epochs, frames, captured = self.observe(profile)
            if cancel.is_set():
                return
            proposal = plan_goal(profile.planner, job["goal"], frames)
            if time.monotonic() - captured > MAX_PLAN_AGE_S:
                raise PlanningError("plan_expired", "The planning observation expired", 409)
            if job["mode"] == "plan_only":
                self.transition(run_id, ("planning",), "planned", plan=proposal)
                return
            with self.host._control_guarded(("run", "system0", "settings", "vla", "watcher"),
                                            actor="agent-api"):
                rtc = job.get("rtc_requested")
                if rtc is None:
                    rtc = bool(self.host._settings_snapshot().get("rtc", False))
                if not self.transition(run_id, ("planning",), "submitting", plan=proposal,
                                       rtc_requested=rtc, rtc_effective=None):
                    return

                def check(admitted):
                    if cancel.is_set() or self.host._stop_epoch != stop_epoch:
                        raise PlanningError("admission_cancelled", "Run cancelled before launch", 409)
                    if time.monotonic() - captured > MAX_PLAN_AGE_S:
                        raise PlanningError("plan_expired", "The planning observation expired", 409)
                    if target is not None:
                        self.check_target(target)
                    if (_device_pin(admitted) != _device_pin(source) or _episode(admitted) != scene
                            or self.generations(admitted, [(instance, capability)
                                                            for instance, capability, _ in epochs]) != epochs):
                        raise PlanningError("scene_changed", "The device binding or scene changed during planning", 409)
                    if admitted.profile.get("reset_before_run"):
                        raise PlanningError("scene_reset_required", "The execution profile resets the planning scene", 409)

                with self.host._state_lock:
                    if self.host._active.get("task_id"):
                        raise PlanningError("device_busy", "A platform run is already active", 409)
                receipt, status = self.host._submit_run_unlocked(
                    _run_request(run_id, job, profile, proposal, rtc=rtc), admission_check=check,
                    cancelled=cancel.is_set, settings_snapshot={}, fast_accept=True,
                    **({"registered_target": target} if target is not None else {}))
            if not receipt.get("accepted"):
                code = receipt.get("code") or ("device_busy" if status == 409 else "admission_failed")
                message = (receipt.get("error") if receipt.get("agent_admission_rejected")
                           else "Native run admission rejected the plan")
                raise PlanningError(code, message, status)
            with self.lock, closing(self.connect()) as db, db:
                current = self.read(db, run_id)
                stopping = cancel.is_set()
                self.save(db, run_id, current, "stop_requested" if stopping else "submitted")
            if stopping:
                self.stop_native(run_id)
        except (PlanningError, control_plane.ControlPlaneError) as exc:
            self.transition(run_id, ("queued", "connecting", "planning", "submitting"),
                            "cancelled" if cancel.is_set() else "failed",
                            error=_job_error(exc))
        except Exception as exc:
            LOGGER.error("goal run %s failed (%s)", run_id, type(exc).__name__)
            if not self.transition(run_id, ("submitting",), "submission_unknown",
                                   error={"code": "submission_unknown", "message": "Check native run status"}):
                self.transition(run_id, ("queued", "connecting", "planning"), "failed", error={
                    "code": "planning_failed", "message": "Planning could not be completed"})
        finally:
            with self.lock:
                self.cancellations.pop(run_id, None)

    def generations(self, source, targets):
        from cerebellum_robot.platform_observations import local_service
        service = local_service()
        if service is None:
            raise PlanningError("observation_unavailable", "Shared observation service is unavailable", 503)
        return service.source_generations(source.motion_addr, targets=targets)

    def check_target(self, target):
        connection = _authorized_connection(self.host, target.machine_id, target.endpoints["rap_addr"])
        if connection is None or connection.get("media_stream_base") != target.connection.get("media_stream_base"):
            raise PlanningError("target_changed", "Registered RAP connection changed", 409)

    def observe(self, profile, *, target=None):
        from cerebellum_robot.platform_observations import local_service
        from server_obs import _capture_platform_obs_payload

        try:
            if target is None:
                source = _device(self.host, profile.system0_id)
            else:
                self.check_target(target)
                source = DeviceSource.capture(machine_id=target.machine_id, profile=target.profile,
                                              motion_addr=target.endpoints["rap_addr"],
                                              media_stream_base=target.endpoints.get("media", ""))
            scene = _episode(source)
            service = local_service()
            if service is None:
                raise PlanningError("observation_unavailable", "Shared observation service is unavailable", 503)
            if target is not None and service.describe(source.motion_addr).runtime_id != target.runtime_id:
                raise PlanningError("target_changed", "Shared RAP connection reports a different runtime", 409)
            observed = _capture_platform_obs_payload(service, source=source)
            captured = time.monotonic()
            frames = observed["images"]
            if (not frames or observed.get("error") or len(frames) > 8
                    or sum(item["byte_length"] for item in frames) > 8 * 1024 * 1024):
                raise PlanningError("observation_unavailable", "No usable fresh planning images", 503)
            targets = [(item["source_instance"], item["source_capability"]) for item in frames]
            epochs = self.generations(source, targets)
            current = {(instance, capability, epoch) for instance, capability, epoch in epochs}
            if any((*target, item["frame_id"].rsplit(":", 1)[0]) not in current
                   for target, item in zip(targets, frames)):
                raise PlanningError("scene_changed", "Camera sources changed during capture", 409)
            if target is not None:
                self.check_target(target)
            elif _device_pin(_device(self.host, profile.system0_id)) != _device_pin(source):
                raise PlanningError("scene_changed", "The device binding changed during capture", 409)
            if _episode(source) != scene:
                raise PlanningError("scene_changed", "The scene changed during capture", 409)
            return source, scene, epochs, frames, captured
        except PlanningError:
            raise
        except Exception as exc:
            raise PlanningError("observation_unavailable", "Fresh planning observations are unavailable", 503) from exc

    def native_status(self, run_id, job):
        from data_sources.json_store import read_dict
        meta = read_dict(self.host._run_file(run_id, "run.json")) or {}
        if type(meta.get("rtc")) is bool:
            job["rtc_effective"] = meta["rtc"]
        document = plan.load(self.host._run_file(run_id, "plan.json"))
        if document:
            job["current_step"] = document.get("active")
            job["steps"] = [{key: step[key] for key in ("id", "instruction", "status", "success_condition", "effect")
                             if key in step} for step in document["steps"]]
            job["confirmed_facts"] = plan.confirmed_effects(document)
        finished = meta.get("status") == "finished"
        if finished:
            verdict = meta.get("verdict") or self.host._watch_verdict(run_id)
            all_complete = bool(document and document["steps"]
                                and all(plan.step_confirmed(step) for step in document["steps"]))
            if meta.get("interrupted"):
                job["state"] = "interrupted"
            elif verdict == "complete" and all_complete and meta.get("loop_rc") in (None, 0):
                job.update(state="succeeded", verdict=verdict)
            elif job.get("stop_confirmed"):
                job["state"] = "stopped"
            elif job.get("stop_requested"):
                job["state"] = "stop_unconfirmed"
            elif (verdict == "error" or meta.get("startup_state") == "failed"
                  or meta.get("loop_rc") not in (None, 0)):
                job.update(state="failed", verdict=verdict)
            else:
                job["state"] = "incomplete"
        elif job["state"] in {"submitted", "submission_unknown"}:
            if meta.get("startup_state") == "failed":
                job["state"] = "failed"
            elif meta.get("startup_state") in {"ready", "started"}:
                job["state"] = "running"
            elif meta.get("startup_state") == "unconfirmed":
                job["state"] = "startup_unconfirmed"
            elif meta or job["state"] == "submitted":
                job["state"] = "starting"
        return job

    def get(self, name, run_id, suffix=None, query=""):
        with closing(self.connect()) as db:
            job = self.read(db, run_id)
        if not job or job["profile_id"] != name:
            return _error("run_not_found", "Run was not found", 404)
        if suffix == "events":
            try:
                limit = max(1, min(int(parse_qs(query).get("limit", [100])[0]), 500))
            except ValueError:
                return _error("invalid_limit", "limit must be an integer", 400)
            native = run_events.collect_events(run_id, limit=limit, sources=(
                "runtime", "watcher", "monitor")
            ) if job["mode"] == "execute" else {"events": []}
            events = [{k: row[k] for k in ("at", "source", "kind", "level", "text") if k in row}
                      for row in native["events"]]
            events = sorted([*job["events"], *events], key=lambda item: item.get("at") or 0)
            return {**self.receipt(run_id), "events": events[-limit:]}, 200
        job.pop("events")
        if job["state"] in {"submitted", "submission_unknown", "stop_requested", "stop_unconfirmed", "stopped"}:
            self.native_status(run_id, job)
        if (job["state"] == "stop_requested"
                or (job["state"] == "submitting" and job.get("stop_requested"))):
            job["state"] = "stopping"
        return {**self.receipt(run_id), **job}, 200

    def stop_native(self, run_id):
        try:
            result = self.host._stop_payload("agent API stop", task_id=run_id, wait_s=5)
        except Exception as exc:
            LOGGER.error("goal run %s stop failed (%s)", run_id, type(exc).__name__)
            result = {"code": "stop_unconfirmed"}
        confirmed = result.get("terminal") is True and result.get("ok") is True
        self.transition(run_id, ("stop_requested",), "stopped" if confirmed else "stop_unconfirmed",
                        stop_confirmed=confirmed, stop_code=result.get("code"))
        return 200 if confirmed else 503

    def stop(self, name, run_id):
        with self.lock, closing(self.connect()) as db, db:
            job = self.read(db, run_id)
            if not job or job["profile_id"] != name:
                return _error("run_not_found", "Run was not found", 404)
            state = job["state"]
            if state in {"queued", "connecting", "planning", "submitting"}:
                self.cancellations[run_id].set()
                if state != "submitting":
                    self.save(db, run_id, job, "cancelled")
                else:
                    self.save(db, run_id, job, state, stop_requested=True)
                return {**self.receipt(run_id), "state": "stopping" if state == "submitting" else "cancelled",
                        "stop_confirmed": None}, 202 if state == "submitting" else 200
            if state == "stop_requested":
                return {**self.receipt(run_id), "state": "stopping", "stop_confirmed": None}, 202
            observed = self.native_status(run_id, dict(job)) if state in {
                "submitted", "submission_unknown", "stop_unconfirmed"} else job
            with self.host._state_lock:
                active = self.host._active.get("task_id") == run_id
            can_retry = observed["state"] == "stop_unconfirmed" and active
            if can_retry or observed["state"] in {"starting", "running", "submission_unknown", "startup_unconfirmed"}:
                self.save(db, run_id, job, "stop_requested", stop_requested=True)
            else:
                return {**self.receipt(run_id), "state": observed["state"],
                        "stop_confirmed": job.get("stop_confirmed")}, 200
        code = self.stop_native(run_id)
        return self.get(name, run_id)[0], code


_SERVICE_LOCK = threading.Lock()
_SERVICE = None


def _service(host):
    global _SERVICE
    config = os.environ.get("CEREBELLUM_AGENT_RUN_PROFILES")
    if not config:
        raise PlanningError("agent_runs_disabled", "Goal API is disabled", 404)
    with _SERVICE_LOCK:
        if _SERVICE is None:
            try:
                profiles = load_profiles(config)
                root = Path(host._run_file("ar-config", "agent-runs.sqlite3")).parent.parent
                storage = root / "_agent_runs"
                storage.mkdir(mode=0o700, parents=True, exist_ok=True)
                _SERVICE = AgentRuns(host, profiles, storage / "runs.sqlite3")
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                LOGGER.error("goal API configuration failed (%s)", type(exc).__name__)
                raise PlanningError("agent_runs_unavailable", "Goal API configuration is unavailable", 503) from exc
        return _SERVICE


def dispatch(handler, host, method, path, query):
    if path != PATH and not path.startswith(PATH + "/"):
        return False
    handler._private_agent_api = True
    match = ROUTE.fullmatch(path)
    try:
        service = _service(host)
        name = service.authorize(handler.headers.get("Authorization", "").encode())
        if name is None:
            raise PlanningError("unauthorized", "A valid profile credential is required", 401)
        if match is None:
            raise PlanningError("not_found", "Route was not found", 404)
        run_id, suffix = match.groups()
        if method == "GET" and run_id and suffix != "stop":
            payload, code = service.get(name, run_id, suffix, query)
        elif method == "POST" and run_id and suffix == "stop":
            payload, code = service.stop(name, run_id)
        elif method == "POST" and run_id is None:
            try:
                length = int(handler.headers.get("Content-Length", "0"))
                if not 1 <= length <= 4096:
                    raise ValueError("invalid body length")
                body = json.loads(handler.rfile.read(length))
            except (UnicodeError, ValueError) as exc:
                raise PlanningError("invalid_json", "Send a JSON object of up to 4096 bytes", 400) from exc
            payload, code = service.create(name, handler.headers.get("Idempotency-Key", ""), body)
        else:
            payload, code = _error("method_not_allowed", "Method is not allowed for this resource", 405)
    except PlanningError as exc:
        payload, code = _error(exc.code, str(exc), exc.status)
    except sqlite3.Error:
        payload, code = _error("storage_unavailable", "Goal API storage is unavailable", 503)
    if method == "POST":
        # Some branches reject a request before reading its body.
        handler.close_connection = True
    handler._send(code, payload)
    return True
