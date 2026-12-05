"""System0 discovery, selection and routing, independent of hardware runtimes.

The host exports these functions; mutable host state is resolved lazily to keep
main's domain boundaries and its existing monkey-patch contract.
"""

import copy
import os
from ipaddress import ip_address
from urllib.parse import urlencode, urlsplit
import system0_devices
import system0_requirements
from system0_inputs import selected_targets
from data_sources.run_source import RunSource
from data_sources.selected_read_source import read_source

_NATIVE_CONTEXT_MISSING = object()


def _native_context_arg(value):
    return value["native_context"] if (
        isinstance(value, dict) and "native_context" in value
    ) else _NATIVE_CONTEXT_MISSING


def _keep_native_context(state, value):
    if isinstance(value, dict) and "native_context" in value:
        state["native_context"] = copy.deepcopy(value["native_context"])
    return state


def _srv():
    import sys
    return sys.modules["server"]

def _discover_system0(selected):
    from cerebellum_robot.platform_observations import local_service
    service=local_service()
    connection=_srv().SYSTEM0_REGISTRY.connections.get(selected)
    old_address = ((_srv().SYSTEM0_BY_ID.get(selected) or {}).get("connection") or {}).get("motion_addr")
    # Validate first; a failed Describe must leave the current live endpoint and
    # its observation sources untouched.  Only a validated replacement may
    # retire cached data (including a same-id address change).
    profile = _srv().SYSTEM0_REGISTRY.resolve(selected, _srv()._LEGACY_SYSTEM0_PROFILES)
    if service is not None:
        for address in {old_address, (connection or {}).get('motion_addr')}:
            if address:
                service.retire(address)
    _srv()._install_adapter_profile(profile)
    _system0_inputs_sync()
    return profile


def _system0_inputs_sync():
    pool = vars(_srv()).get("_system0_inputs")
    if pool is not None:
        pool.sync(_srv().SYSTEM0_REGISTRY.connections, _srv().SYSTEM0_BY_ID)


def _system0_input_read_payload(req):
    from observations import ObservationError
    try:
        if not isinstance(req, dict) or set(req) - {"system0", "targets", "inspection"}:
            raise ValueError("input read accepts only system0, targets and optional inspection")
        options={'inspection':req['inspection']} if 'inspection' in req else {}
        return _srv()._system0_inputs.read_once(req.get("system0"), req.get("targets"),**options), 200
    except KeyError:
        return {"ok": False, "error": "unknown input System0"}, 404
    except (ValueError, TypeError) as exc:
        return {"ok": False, "error": str(exc)}, 400
    except ObservationError as exc:
        return {"ok": False, "error": str(exc), "code":exc.code}, 503
    except (StopIteration, _srv().grpc.RpcError) as exc:
        return {"ok": False, "error": f"input read failed: {exc}"}, 503


def _system0_input_remove_payload(req):
    with _srv()._SYSTEM0_INPUT_LOCK:
        if not _srv()._run_lock.acquire(blocking=False):
            return {"ok": False, "error": "busy: cannot remove inputs during a task"}, 409
        try:
            key = req.get("system0")
            if key == _srv()._system0_selected_id():
                return {"ok": False, "error": "请先切换主 System0，再移除此连接"}, 409
            if any(value.get("system0") == key for value in
                   system0_devices.merge_selection(_srv()._system0).values()):
                return {"ok": False, "error": "请先取消主从端选择，再移除此连接"}, 409
            if _srv().SYSTEM0_REGISTRY.path is None:
                from pathlib import Path
                root = _srv().os.path.dirname(_srv().SYSTEM0_PATH) or "."
                _srv().SYSTEM0_REGISTRY.path = Path(root) / "system0-connections.json"
            _srv().SYSTEM0_REGISTRY.remove(key)
            from cerebellum_robot.platform_observations import local_service
            service=local_service()
            if service is not None: service.reconcile()
            _srv().SYSTEM0_BY_ID.pop(key, None)
            _system0_inputs_sync()
            return _srv()._system0_inputs.snapshot(), 200
        except (ValueError, TypeError, OSError) as exc:
            return {"ok": False, "error": str(exc)}, 400
        finally:
            _srv()._run_lock.release()


def _start_adapter_discovery_retry():
    from connection_recovery import ConnectionRecovery
    return ConnectionRecovery(
        lambda: _recovery_candidates(include_online=True),
        _probe_declaration, _publish_declaration, refresh_s=30.0,
    ).start()


def _probe_declaration(connection):
    host = _srv()
    previous = host.SYSTEM0_BY_ID.get(connection["id"])
    return previous, host.SYSTEM0_REGISTRY.probe(connection)


def _publish_declaration(connection, result, error):
    if error:
        # Transient errors must not evict a working declaration.
        return _publish_recovery(connection, None, error)
    previous, profile = result
    return _publish_recovery(connection, profile, "", previous=previous)


def _recovery_candidates(*, include_online=False):
    """Capture connection identities, without waiting behind config changes."""
    host = _srv()
    if not host._SYSTEM0_INPUT_LOCK.acquire(blocking=False):
        return None
    try:
        if not host.SYSTEM0_LOCK.acquire(blocking=False):
            return None
        try:
            registry = host.SYSTEM0_REGISTRY
            return {key: connection for key, connection in registry.connections.items()
                    if include_online or key in registry.errors}
        finally:
            host.SYSTEM0_LOCK.release()
    finally:
        host._SYSTEM0_INPUT_LOCK.release()


def _publish_recovery(connection, profile, error, *, previous=_NATIVE_CONTEXT_MISSING):
    """Commit a still-current candidate; all network and thread waits stay outside.

    Explicit registration already retired the old observation cache before its
    failed probe. Recovery of the same configured endpoint must not retire it
    again or disturb another profile sharing that address.
    """
    import trajectory_replay
    host = _srv()
    finish = None
    if not host._SYSTEM0_INPUT_LOCK.acquire(blocking=False):
        return False
    try:
        # Failure only refreshes an existing offline error; it never owns motion.
        if profile is not None and not host._run_lock.acquire(blocking=False):
            return False
        try:
            if not host.SYSTEM0_LOCK.acquire(blocking=False):
                return False
            try:
                key, registry = connection["id"], host.SYSTEM0_REGISTRY
                if registry.connections.get(key) is not connection:
                    return True
                installed = host.SYSTEM0_BY_ID.get(key)
                if previous is _NATIVE_CONTEXT_MISSING:
                    if key not in registry.errors:
                        return True
                elif installed is not previous:
                    return True  # Explicit discovery published after this probe started.
                if profile is None:
                    registry.errors[key] = error
                    return True
                if previous is not _NATIVE_CONTEXT_MISSING and installed and key not in registry.errors:
                    if installed.get("declaration_revision") == profile.get("declaration_revision"):
                        return True
                    old_runtime = (installed.get("descriptor") or {}).get("runtime_id")
                    new_runtime = (profile.get("descriptor") or {}).get("runtime_id")
                    if old_runtime and old_runtime != new_runtime:
                        return True  # A different device at the same address requires explicit refresh.
                if (host._active.get("instruction") or host._teleop_state.get("active")
                        or host._home_operation is not None or trajectory_replay.is_busy()):
                    return False
                try:
                    host._install_adapter_profile(profile)
                    pool = vars(host).get("_system0_inputs")
                    if pool is not None:
                        finish = pool.sync(registry.connections, host.SYSTEM0_BY_ID, defer_io=True)
                except Exception:
                    if installed is None:
                        host.SYSTEM0_BY_ID.pop(key, None)
                    else:
                        host.SYSTEM0_BY_ID[key] = installed
                    raise
                registry.errors.pop(key, None)
                if key in (host._system0["system0"], system0_devices.execution_id(host._system0)):
                    host._invalidate_system0_observations()
            finally:
                host.SYSTEM0_LOCK.release()
        finally:
            if profile is not None:
                host._run_lock.release()
    finally:
        host._SYSTEM0_INPUT_LOCK.release()
    if finish is not None:
        finish()
    host._request_control_refresh()
    return True


def _system0_selection_error():
    return str(vars(_srv()).get("SYSTEM0_SELECTION_ERROR") or "").strip()


def _system0_selection_failure(selected, error, marker=None,
                               native_context=_NATIVE_CONTEXT_MISSING):
    """Keep a persisted provider selection visible but non-executable.

    This is not a log-only fallback: the selected id stays selected, the profile
    has no capabilities/connection, the runtime-wide error gates every motion
    entry point, and only an explicit activate/configure+activate clears it.
    """
    selected = str(selected or "").strip()
    placeholder = {
        "id": selected,
        "label": selected,
        "kind": "unavailable",
        "summary": "Provider-selected System0 unavailable",
        "actuators": [],
        "max_action_interpolation": 0,
        "action_chunk_alignment": False,
        "descriptor_source": "unavailable",
        "discovery_error": error,
        "status": "unavailable",
        "scenes": (),
        "checks": (),
        "scene_switch_mode": "none",
        "connection": {
            "id": selected, "motion_addr": "", "configured": False},
    }
    placeholder.update({
        flag: False for flag in getattr(_srv(), "SYSTEM0_FLAGS", {})})
    _srv()._install_adapter_profile(placeholder)
    setattr(_srv(), "SYSTEM0_SELECTION_ERROR", error)
    state = {
        "system0": selected,
        "gripper_reverse": False,
        "scene_by_system0": {},
        **system0_devices.merge_selection({'system0': selected}),
        "slave_explicit": False,
        "updated_at": None,
    }
    if isinstance(marker, dict):
        state["provider"] = dict(marker)
    if native_context is not _NATIVE_CONTEXT_MISSING:
        state["native_context"] = copy.deepcopy(native_context)
    return state


def _load_system0():
    # 读原语平移 json_store.read_dict：缺文件/坏 JSON/顶层非 dict（旧代码靠
    # except AttributeError 兜底的那类）一律归 None，直接走 env 默认分支；
    # 没有 provider 标记的旧用户文件继续按旧控制流处理。带 provider 标记的
    # 选择一旦不再匹配，绝不回退到 env/默认适配器，而是保持选中并全局 fail
    # closed，等待既有 activate 入口显式重选。
    value = _srv().json_store.read_dict(_srv().SYSTEM0_PATH)
    if value is not None:
        selected = str(value.get("system0") or "").strip()
        try:
            check = getattr(
                _srv().SYSTEM0_REGISTRY, "provider_selection_error", None)
            selection_error = check(value) if callable(check) else None
        except Exception as exc:  # noqa: BLE001 - fail closed on check failure
            selection_error = (
                "provider selection check failed: "
                f"{type(exc).__name__}: {exc}")
        if selection_error:
            return _system0_selection_failure(
                selected, selection_error, value.get("provider"),
                _native_context_arg(value))
        if isinstance(value.get("provider"), dict) and (
                selected not in _srv().SYSTEM0_BY_ID
                or not system0_devices.execution_supported(_srv().SYSTEM0_BY_ID[selected])):
            return _system0_selection_failure(
                selected,
                f"trusted RAP provider {selected or '<empty>'} has no "
                "executable discovered profile",
                value.get("provider"), _native_context_arg(value))
        if selected in _srv().SYSTEM0_BY_ID and system0_devices.execution_supported(_srv().SYSTEM0_BY_ID[selected]):
            raw_scenes = value.get("scene_by_system0")
            raw_scenes = raw_scenes if isinstance(raw_scenes, dict) else {}
            scene_by_system0 = {}
            for profile_id, raw_scene in raw_scenes.items():
                profile = _srv().SYSTEM0_BY_ID.get(str(profile_id))
                scene = str(raw_scene or "").strip()
                valid = {
                    str(item.get("id") or "")
                    for item in (profile or {}).get("scenes", ())
                }
                if scene and scene in valid:
                    scene_by_system0[str(profile_id)] = scene
            setattr(_srv(), "SYSTEM0_SELECTION_ERROR", None)
            state = {
                "system0": selected,
                # 主从双臂实机按厂商原始方向工作：主臂扣下 -> 从臂闭合。
                # 反转开关默认 OFF；只有操作员显式开启才改为扣下 -> 打开。
                "gripper_reverse": bool(value.get("gripper_reverse", False)),
                "scene_by_system0": scene_by_system0,
                **system0_devices.merge_selection(value),
                "slave_explicit": value.get('slave_explicit', 'slave' in value),
                "updated_at": value.get("updated_at"),
            }
            if isinstance(value.get("provider"), dict):
                state["provider"] = dict(value["provider"])
            return _keep_native_context(state, value)
    setattr(_srv(), "SYSTEM0_SELECTION_ERROR", None)
    env = str(_srv().os.environ.get("CEREBELLUM_SYSTEM0") or "").strip()
    executors = {key: profile for key, profile in _srv().SYSTEM0_BY_ID.items()
                 if system0_devices.execution_supported(profile)}
    selected = env if env in executors else (_srv().DEFAULT_SYSTEM0_ID if _srv().DEFAULT_SYSTEM0_ID in executors else next(iter(executors)))
    state = {
        "system0": selected,
        "gripper_reverse": False,
        "scene_by_system0": {},
        **system0_devices.merge_selection({"system0": selected}),
        "slave_explicit": False,
        "updated_at": None,
    }
    return _keep_native_context(state, value)


def _system0_selected_id():
    with _srv().SYSTEM0_LOCK:
        return _srv()._system0["system0"]


def _system0_execution_id():
    """Execution defaults to the selected slave, including an explicit unbind.

    The legacy system0 key is a settings anchor. merge_selection only uses
    it for old records without a slave selection; it cannot override None.
    """
    source = read_source(_srv())
    if source is not None:
        return source.machine_id
    with _srv().SYSTEM0_LOCK:
        return system0_devices.execution_id(_srv()._system0)


def _system0_scene_options(system0_id=None):
    selected = str(system0_id or "").strip() or _system0_execution_id()
    profile = _srv().SYSTEM0_BY_ID.get(selected) or {}
    return [dict(item) for item in profile.get("scenes", ())]


def _system0_selected_scene(system0_id=None):
    """Selected scene for a simulator, or ``None`` for hardware profiles.

    Selections are kept per System 0 so each simulator restores its own last
    scene instead of leaking an incompatible id into another adapter.
    Missing/legacy state falls back to the first registered scene.
    """
    selected = str(system0_id or "").strip() or _system0_execution_id()
    options = _srv()._system0_scene_options(selected)
    if not options:
        return None
    valid = {str(item.get("id") or "") for item in options}
    # Dynamic adapters own the actual scene, including changes from another UI.
    descriptor = (_srv().SYSTEM0_BY_ID.get(selected) or {}).get("descriptor", {})
    if descriptor.get("selected_scene") in valid:
        return descriptor["selected_scene"]
    with _srv().SYSTEM0_LOCK:
        saved = str((_srv()._system0.get("scene_by_system0") or {}).get(selected) or "")
    return saved if saved in valid else str(options[0]["id"])


def _system0_capability(name, system0_id=None):
    source = read_source(_srv(), system0_id)
    if source is not None:
        return bool(source.profile.get(name))
    selected = str(system0_id or "").strip() or _system0_execution_id()
    if selected in _srv().SYSTEM0_REGISTRY.errors:
        return False
    profile = _srv().SYSTEM0_BY_ID.get(selected) or {}
    return bool(profile.get(name))


def _system0_motion_addr(system0_id=None):
    """Resolve the motion endpoint owned by one System 0 profile.

    The physical endpoint keeps the historical CEREBELLUM_MOTION_ADDR contract;
    ManaEnv keeps its compatibility address for legacy deployments. New
    adapters always provide their endpoint through the connection registry.
    """
    source = read_source(_srv(), system0_id)
    if source is not None:
        return source.motion_addr
    selected = str(system0_id or "").strip() or _system0_execution_id()
    if not selected:
        return ''
    current = str((vars(_srv()).get("_system0") or {}).get("system0") or "")
    if _system0_selection_error() and selected == current:
        # Never hand a stale provider selection the env/default endpoint.
        return ""
    connection = _srv().SYSTEM0_REGISTRY.connections.get(selected)
    if not connection:
        discovered = (_srv().SYSTEM0_BY_ID.get(selected) or {}).get('connection') or {}
        connection = discovered if discovered.get('configured') else None
    if connection and connection.get('motion_addr'):
        return connection['motion_addr']
    # Compatibility addresses for deployments without a connection registry.
    return {"manaenv": _srv().CEREBELLUM_MANAENV_MOTION_ADDR,
            "dual-arm-master-slave": _srv().CEREBELLUM_MOTION_ADDR}.get(selected, '')


def _system0_media_stream_base(system0_id=None):
    """Resolve the optional WHEP base owned by one System 0 profile.

    Motion GetObs remains the portable observation path.  The same profile URL
    also lets System 1 prefer a WHEP media ingress for remote recording when a
    WebRTC receiver is installed; keeping it profile-scoped prevents an active
    simulator MediaMTX stream from being used after switching to a physical
    robot (and vice versa).
    """
    source = read_source(_srv(), system0_id)
    if source is not None:
        return source.media_stream_base
    selected = str(system0_id or "").strip() or _system0_execution_id()
    if not selected:
        return ''
    current = str((vars(_srv()).get("_system0") or {}).get("system0") or "")
    if _system0_selection_error() and selected == current:
        return ""
    connection = _srv().SYSTEM0_REGISTRY.connections.get(selected)
    if connection:
        media = _srv().SYSTEM0_BY_ID[selected].get("descriptor", {}).get("media", {})
        configured = str(connection.get("media_stream_base") or "").strip()
        if configured:
            return configured
        # The address-only compatibility registry intentionally leaves the
        # media field empty. Preserve the historical environment override so
        # older deployments still expose their WHEP endpoint until the
        # operator saves an explicit per-profile media URL.
        return str(media.get("stream_base") or {
            "manaenv": _srv().CEREBELLUM_MANAENV_MEDIA_STREAM_BASE,
            "dual-arm-master-slave": _srv().CEREBELLUM_MEDIA_STREAM_BASE,
        }.get(selected, ""))
    return {"manaenv": _srv().CEREBELLUM_MANAENV_MEDIA_STREAM_BASE,
            "dual-arm-master-slave": _srv().CEREBELLUM_MEDIA_STREAM_BASE}.get(selected, "")


def _system0_mjpeg_url(camera_id):
    """Return adapter MJPEG URL for browser proxy, rewriting loopback to the adapter host."""
    from urllib.parse import urlsplit, urlunsplit
    source = read_source(_srv())
    selected = source.machine_id if source is not None else _system0_execution_id()
    for camera in _system0_camera_streams(selected, execution_source=source):
        if camera.get("id") != camera_id:
            continue
        raw = str(camera.get("mjpeg_url") or "").strip()
        if not raw:
            return ""
        parts = urlsplit(raw)
        if parts.hostname in ("127.0.0.1", "localhost", "::1"):
            motion = source.motion_addr if source is not None else _srv()._system0_motion_addr(selected)
            host = motion.rsplit(":", 1)[0] if motion else ""
            if host:
                netloc = f"{host}:{parts.port}" if parts.port else host
                return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        return raw
    return ""


def _native_home_rows(descriptor):
    return [
        cap for cap in (descriptor or {}).get("rap_capabilities") or []
        if cap.get("capability") == "return_home"
        and str(cap.get("instance_id") or "").strip()
        and (cap.get("definition") or {}).get("kind") == "action"
    ]


def _home_duration_available(descriptor):
    """A single trajectory duration applies only when every native target declares it."""
    rows = _native_home_rows(descriptor)
    return bool(rows) and all(
        "duration_s" in ((cap["definition"].get("input") or {}).get("properties") or {})
        for cap in rows
    )


def _system0_home_duration_available(system0_id=None):
    source = read_source(_srv(), system0_id)
    if source is not None:
        return _home_duration_available(source.profile.get("descriptor"))
    selected = str(system0_id or "").strip() or _system0_execution_id()
    profile = _srv().SYSTEM0_BY_ID.get(selected) or {}
    return _home_duration_available(profile.get("descriptor") or {})


def _system0_camera_streams(system0_id=None, *, execution_source=None, declared_only=False):
    source = execution_source or read_source(_srv(), system0_id)
    selected = source.machine_id if source is not None else (system0_id or _system0_execution_id())
    if not selected:
        return []
    profile = (source.profile_copy() if source is not None else
               _srv().SYSTEM0_BY_ID.get(selected) or {})
    descriptor = profile.get("descriptor") or {}
    cameras = descriptor.get("cameras")
    # Native v3 profiles installed before the camera projection fix can carry
    # slot names without stream descriptors. Re-describe this one endpoint (the
    # descriptor is a small read) instead of showing a permanently black panel.
    if (not cameras and not isinstance(source, RunSource)
            and descriptor.get("rpc_service") == "rap.v3.RAP"):
        connection = profile.get("connection") or {}
        address = (source.motion_addr if source is not None else
                   connection.get("motion_addr") or _srv()._system0_motion_addr(selected))
        if address:
            try:
                from rap_discovery import describe as describe_rap
                fresh = describe_rap({"id": selected, "motion_addr": address})
                if fresh.get("cameras"):
                    cameras = fresh["cameras"]
                    profile["descriptor"] = {**descriptor, "cameras": cameras}
            except Exception as exc:
                print(f"[system0] camera refresh failed for {selected}: {exc}", flush=True)
    if cameras is None and declared_only:
        cameras = []
    if cameras is None:
        # Explicit old-deployment compatibility; new adapters own all paths.
        cameras = [
            {"id": "camera_left", "label": "左臂", "role": "left_wrist", "stream_path": "live/0"},
            {"id": "camera_front", "label": "前视", "role": "head", "stream_path": "live/1"},
            {"id": "camera_right", "label": "右臂", "role": "right_wrist", "stream_path": "live/2"},
        ]
    base = (source.media_stream_base if source is not None else
            _srv()._system0_media_stream_base(selected)).rstrip("/")
    # Match GetObs, frame routes and grounding's canonical camera IDs. The UI
    # uses this stream_id to select JPEG fallback frames when WHEP disconnects.
    result = [{"id": camera["id"], "stream_id": camera.get("stream_id") or camera["id"],
             "label": camera.get("label") or camera["id"], "role": camera.get("role", ""),
             **({'display_label': camera['display_label']} if camera.get('display_label') else {}),
             "mjpeg_url": camera.get("mjpeg_url", ""),
             "whep_url": camera.get("whep_url") or (
                 base + "/" + camera["stream_path"] + "/whep"
                 if base and camera.get("stream_path") else "")}
            for camera in cameras]
    endpoint=getattr(_srv(),"_media_relay",None)
    if endpoint is not None:
        for camera in result:
            extra = endpoint.urls(selected, camera['id'])
            # The browser prefers WHEP. Do not advertise a relay path when the
            # source only declared MJPEG and do not erase the real MJPEG URL.
            if camera.get("mjpeg_url"):
                extra.pop("whep_url", None)
            # Native WHEP is the resident owner's ingress. Viewers consume
            # the shared platform pool, including fallback and source fencing.
            camera.update({key: value for key, value in extra.items()
                           if value or not camera.get(key)})
    return result


def _system0_observation_key():
    source = read_source(_srv())
    if source is not None:
        return source.observation_key
    with _srv().SYSTEM0_LOCK:
        execution = _system0_execution_id()
        return (execution, _srv()._system0_motion_addr(execution), _srv()._system0.get("updated_at"))


def _invalidate_system0_observations():
    from server_obs import invalidate_observations
    invalidate_observations()
    # A browser must not consume queued gestures from the previous executor.
    clearer = getattr(_srv(), "_clear_physical_button_events", None)
    if clearer is not None:
        clearer()


def _public_desktop_outside_scope(option, system0_id):
    allowed = option.get('system0_ids') or []
    return (option.get('transport') == 'wallx-public-v2'
            and str(option.get('embodiment') or '').startswith('teletwin_desktop/')
            and bool(allowed) and (not isinstance(allowed, (list, tuple)) or system0_id not in allowed))


def _vla_supports_system0(option, system0_id, *, profile=None):
    # The platform VLA transports currently produce dual-arm 14D actions. Hand
    # adapters remain discoverable and self-testable, but are not offered an
    # incompatible model merely because a registry entry omitted system0_ids.
    if _public_desktop_outside_scope(option, system0_id):
        return False
    source = read_source(_srv(), system0_id)
    frozen = profile is not None or source is not None
    if profile is None:
        profile = (source.profile_copy() if source is not None else
                   _srv().SYSTEM0_BY_ID.get(system0_id) or {})
    descriptor = profile.get("descriptor") or {}
    if descriptor.get("rpc_service", "").startswith("rap."):
        from rap_discovery import supports_vla
        return (not profile.get("discovery_error")
                and (frozen or system0_id not in _srv().SYSTEM0_REGISTRY.errors)
                and supports_vla(descriptor, option))
    if descriptor.get("motion_contract") in {
            "cerebellum.motion.v1/shadow-hand-joint20",
            "cerebellum.motion.v1/wuji-hand-v1-joint20"}:
        return False
    allowed = option.get("system0_ids") or []
    return not allowed or system0_id in allowed


def _system0_vla_options(system0_id=None, *, profile=None, registry=None):
    selected = str(system0_id or "").strip() or _system0_execution_id()
    current = str((vars(_srv()).get("_system0") or {}).get("system0") or "")
    if (profile is None and read_source(_srv(), selected) is None
            and _system0_selection_error() and selected == current):
        return []
    registry = _srv()._vla_backends() if registry is None else registry
    from cerebellum_robot.vla_profile import observation_references
    from data_sources.vla_negotiation import negotiate
    source = read_source(_srv(), selected)
    machine = profile if profile is not None else (
        source.profile_copy() if source is not None else _srv().SYSTEM0_BY_ID.get(selected) or {})
    options = []
    for option in registry["options"]:
        if not _srv()._vla_supports_system0(option, selected, **({"profile": profile} if profile is not None else {})):
            continue
        if observation_references(option):
            option, report = negotiate(machine.get("descriptor") or {}, option)
            if not report["compatible"]:
                continue
        options.append(option)
    return options


def _system0_vla_compatibility(system0_id=None, *, profile=None):
    """Explain every registered model, including models omitted from selection."""
    from cerebellum_robot.vla_profile import observation_references
    from data_sources.vla_negotiation import evaluate
    selected = str(system0_id or '').strip() or _system0_execution_id()
    source = read_source(_srv(), selected)
    frozen = profile is not None or source is not None
    if profile is None:
        profile = source.profile_copy() if source is not None else (_srv().SYSTEM0_BY_ID.get(selected) or {})
    reports = []
    for option in _srv()._vla_backends()['options']:
        report = evaluate(profile.get('descriptor') or {}, option)
        report['machine_id'] = selected
        if (not observation_references(option)
                and not (profile.get('descriptor') or {}).get('rpc_service', '').startswith('rap.')):
            compatible = _srv()._vla_supports_system0(option, selected, profile=profile)
            report.update(compatible=compatible, status='direct' if compatible else 'unsupported',
                          summary='使用已配置的旧版执行契约' if compatible else '旧版执行配置未允许该模型',
                          reasons=[] if compatible else [dict(code='legacy_binding_restricted', message='旧版执行配置未允许该模型')])
        if _public_desktop_outside_scope(option, selected):
            summary = '此 Desktop 夹爪配置仅适用于已绑定的 System0'
            report.update(compatible=False, status='unsupported', summary=summary,
                          reasons=[{'code': 'desktop_binding_scoped', 'message': summary}])
        error = profile.get('discovery_error') or ('' if frozen else _srv().SYSTEM0_REGISTRY.errors.get(selected))
        if error:
            report.update(compatible=False, status='unavailable', summary='设备离线或声明读取失败：'+str(error))
            report['reasons'].insert(0, dict(code='device_unavailable', message=report['summary']))
        reports.append(report)
    return reports


def _system0_vla_backend(system0_id=None, requested=None, *, profile=None, registry=None,
                         use_compatible_default=False, return_option=False):
    """Resolve a connection variant, or a compatible default for an inherited preference."""
    selected = str(system0_id or "").strip() or _system0_execution_id()
    kwargs = {}
    if profile is not None:
        kwargs["profile"] = profile
    if registry is not None:
        kwargs["registry"] = registry
    options = _srv()._system0_vla_options(selected, **kwargs)
    def choice(option):
        return option if return_option else str(option["id"]) if option else ""

    if not options:
        return choice(None)
    by_choice = {option["id"]: option for option in options}
    requested_id = str(requested or "").strip().lower()
    if requested_id:
        if requested_id in by_choice:
            return choice(by_choice[requested_id])
        from cerebellum_robot.action_catalog import same_connection, source_id
        registry = _srv()._vla_backends() if registry is None else registry
        by_id = registry.get("by_id") or {item["id"]: item for item in registry.get("options", [])}
        registered = by_id.get(requested_id)
        if registered:
            equivalent = next((option for option in options if same_connection(registered, option)), None)
            if equivalent is not None:
                return choice(equivalent)
        if not use_compatible_default:
            return choice(None)
        if registered:
            options = [option for option in options if source_id(option) == source_id(registered)]
            if not options:
                return choice(None)
            by_choice = {option["id"]: option for option in options}
    registry = _srv()._vla_backends() if registry is None else registry
    registry_default = str(registry.get("default") or "").strip().lower()
    return choice(by_choice.get(registry_default) or options[0])


def _vla_execution_timing(vla_option, system0_id):
    """Resolve model cadence plus the System 0-capped interpolation value."""
    model_control_hz = float(vla_option.get("model_control_hz") or 16)
    requested_interpolation = (
        int(vla_option["interpolation"])
        if vla_option.get("interpolation") is not None
        else 10
    )
    effective_interpolation = _srv()._system0_action_interpolation(
        system0_id, requested_interpolation
    )
    return model_control_hz, requested_interpolation, effective_interpolation


def _adapter_scene_call(system0_id, method, payload=None):
    import motion_client
    transport = motion_client.stub_raw(_srv()._system0_motion_addr(system0_id))
    state = transport.env_read("GetState")
    if method == "SelectScene":
        seed = {"seed": payload["seed"]} if payload.get("seed") is not None else {}
        state = transport.env_reset(task=payload["scene"], expected_episode_id=state["episode_id"], timeout=1200, **seed)
    elif method != "Status":
        raise ValueError("unknown environment operation")
    return {"ok": True, "scene_state": ("ready" if state.get("ready") else "failed" if state.get("error") else "loading"),
            "selected_scene": state.get("task"), "current_scene": state.get("task"), **state}


def _scene_changes():
    from scene_operations import SceneChanges
    host = _srv()
    with host.SYSTEM0_LOCK:
        current = vars(host).get('_scene_changes_controller')
        if current is None:
            current = host._scene_changes_controller = SceneChanges()
        return current


def _scene_runtime(system0_id):
    from observations import ObservationError
    from cerebellum_robot.platform_observations import ObservationClientError
    profile = _srv().SYSTEM0_BY_ID.get(system0_id, {})
    if profile.get("scene_switch_mode") not in ("restart", "hot"):
        return None
    operation = _scene_changes().status(system0_id)
    if operation and operation['scene_state'] in ('loading', 'failed'):
        return operation
    try:
        status = _adapter_scene_call(system0_id, "Status")
        selected_scene = status.get("selected_scene")
        if selected_scene in {item["id"] for item in profile.get("scenes", ())}:
            with _srv().SYSTEM0_LOCK:
                profile["descriptor"]["selected_scene"] = selected_scene
        return status
    except (ObservationError, ObservationClientError) as exc:
        if exc.code == "device_reset_failed":
            return {"scene_state": "failed", "error": "场景重置失败，设备保持隔离；需要确认停止并恢复仿真"}
        if exc.code == "device_suspended" and str(exc) == "environment reset":
            return {"scene_state": "loading", "detail": "仿真正在重置场景"}
        return {"scene_state": "unavailable", "error": f"场景状态暂不可达：{exc}"}
    except _srv().grpc.RpcError as exc:
        if exc.code() == _srv().grpc.StatusCode.RESOURCE_EXHAUSTED:
            return {"scene_state": "loading", "detail": "仿真正在初始化"}
        return {"scene_state": "unavailable", "error": "场景状态暂不可达，正在重试"}


def _system0_teleop_features(devices, *, execution_source=None):
    """Capability-gate 主从跟随 / 夹爪方向反转 on the selected machines.

    master_follow needs the master machine to accept follow-trajectory output
    (plan(follow=True)) and the slave machine's state pair to sustain ≥10 Hz;
    gripper_reverse needs set_gripper_position on both slave arms.
    """
    profiles = _srv().SYSTEM0_BY_ID
    master_id = (devices.get("master") or {}).get("system0")
    slave_id = (execution_source.machine_id if execution_source is not None else
                (devices.get("slave") or {}).get("system0"))
    master_descriptor = (profiles.get(master_id) or {}).get("descriptor") or {}
    slave_descriptor = ((execution_source.profile_copy() if execution_source is not None else
                         profiles.get(slave_id) or {}).get("descriptor") or {})
    follow = (system0_requirements.follow_modes(
                  master_descriptor, slave_descriptor,
                  same_runtime=bool(master_id) and master_id == slave_id)
              if master_id and slave_id else
              {"mode": None, "modes": [], "warnings": [],
               "requirements": [], "missing": []})
    rate_ok = bool(slave_id) and (
        system0_requirements.state_rate_hz(slave_descriptor, "slave") >= 10)
    # 角色由应用层定义：只要存在任一可用路径（native / 平台姿态 / 平台关节），
    # 就不再因为「机器没声明主从跟随」而判不可用。
    # RoboDojo 的 move-eef/关节动作是绝对目标，不是可镜像的轨迹；它的契约
    # 不支持主从跟随（descriptor 自带 master_follow_available=false），这里
    # 必须按契约排除，否则 UI 会亮起跟随开关、run 再把 slave_left 轨迹发过去。
    slave_contract = str(slave_descriptor.get("motion_contract") or "")
    master_follow = bool(master_id and slave_id and follow["mode"] and rate_ok
                         and not slave_contract.startswith("rap://robodojo/")
                         and (slave_descriptor.get("capabilities") or {})
                         .get("master_follow_available") is not False)
    from cerebellum_robot.motion_bridge import select_adapter as _select_adapter
    adapter = _select_adapter(slave_descriptor) if slave_descriptor else None
    master_modes = system0_requirements.input_modes(master_descriptor) if master_descriptor else None
    return {
        "master_input_modes": master_modes,
        "master_input_mode": (master_modes or {}).get("default"),
        "slave_adapter": ({key: adapter[key] for key in ("id", "label", "capability", "action")}
                          if adapter else None),
        "master_follow": master_follow,
        "master_follow_mode": follow["mode"] if master_follow else None,
        "master_follow_modes": follow["modes"],
        "master_follow_warnings": follow["warnings"],
        "master_follow_missing": follow["missing"],
        "gripper_reverse": bool(
            slave_id and system0_requirements.gripper_supported(slave_descriptor)),
    }


def _system0_machines_payload(include_capabilities=False, machine_id=None):
    """轻量读面：只回已注册 RAP 机清单，供 WebUI 清单轮询（3s）。

    全量 ``/system0`` 一次 ~117KB（options 里每台机的能力声明重复一遍），
    清单只需要在线/角色/能力数这几项；单台详情按 id 单独取全量。
    """
    with _srv().SYSTEM0_LOCK:
        machines = system0_devices.machines_payload(
            _srv().SYSTEM0_BY_ID, _srv().SYSTEM0_REGISTRY.connections,
            _srv().SYSTEM0_REGISTRY.errors,
            include_capabilities=include_capabilities)
    if machine_id is not None:
        machine = next((m for m in machines if m["id"] == machine_id), None)
        if machine is not None:
            debug_url = os.environ.get("CEREBELLUM_RAP_DEBUG_URL")
            if debug_url and machine.get("protocol_version") == "3":
                machine["debug_url"] = f"{debug_url.rstrip('/')}/?{urlencode({'machine': machine_id})}"
            # A device inspector reads this device's declared cameras without
            # changing the executor or falling back to its global /obs stream.
            cameras = _system0_camera_streams(machine_id, declared_only=True) if machine["online"] else []
            relay = getattr(_srv(), "_media_relay", None)
            if relay is not None:
                for camera in cameras:
                    camera.update(relay.urls(machine_id, camera["id"]))
            machine["camera_streams"] = cameras
            # 详情按需取这台机自己的实时能力事实，功能画像不合并其它机器。
            try:
                stub = _srv().motion_client.stub(machine.get("address") or "")
                status = stub.status(timeout=2)
                availability = {(c.instance_id, c.capability): c.availability
                                for c in status.capabilities}
                profile = _srv().SYSTEM0_BY_ID.get(machine_id) or {}
                descriptor = {**(profile.get("descriptor") or {}), "id": machine_id,
                              "platform_features": dict(profile.get("platform_features") or {}),
                              "interfaces": profile.get("interfaces") or ()}
                from system0_features import report as _feature_report
                machine["features"] = _feature_report(descriptor, descriptor, availability)["features"]
                machine["capability_availability"] = {
                    f"{instance}.{capability}": value
                    for (instance, capability), value in availability.items()}
            except Exception as exc:
                machine["live_error"] = str(exc)
        return {"ok": True, "machine": machine}
    return {"ok": True, "machines": machines}


def _system0_snapshot():
    source = read_source(_srv())
    source_profile = source.profile_copy() if source is not None else None
    with _srv().SYSTEM0_LOCK:
        selected = _srv()._system0["system0"]
        gripper_reverse = bool(_srv()._system0.get("gripper_reverse", False))
        updated_at = _srv()._system0["updated_at"]
        devices = system0_devices.payload(_srv()._system0, _srv().SYSTEM0_BY_ID)
        machines = system0_devices.machines_payload(
            _srv().SYSTEM0_BY_ID, _srv().SYSTEM0_REGISTRY.connections,
            _srv().SYSTEM0_REGISTRY.errors)
    saved_vla = _srv()._settings_snapshot().get("vla_backend")
    slave_id = (source.machine_id if source is not None else
                (devices.get("slave") or {}).get("system0") or '')
    scene_runtime = _scene_runtime(slave_id)
    master_id = (devices.get("master") or {}).get("system0")
    from system0_features import report as _feature_report
    def _descriptor(profile_id):
        profile = (source_profile if source is not None and profile_id == source.machine_id else
                   _srv().SYSTEM0_BY_ID.get(profile_id) or {})
        descriptor = profile.get("descriptor") or {}
        return {**descriptor, "id": profile_id,
                # 平台级功能事实（录像/接管回放由 System 1 判定，见 system0_registry），
                # 功能画像必须用同一份事实，不能只按远端接口名猜。
                "platform_features": dict(profile.get("platform_features") or {}),
                "interfaces": profile.get("interfaces") or descriptor.get("interfaces") or []}
    slave_descriptor = _descriptor(slave_id)
    slave_availability = None
    if ((source is not None and source.motion_addr)
            or (source is None and not _system0_selection_error() and slave_id)):
        try:
            stub = _srv().motion_client.stub(
                source.motion_addr if source is not None else _srv()._system0_motion_addr(slave_id))
            status = stub.status(timeout=2)
            slave_availability = {(c.instance_id, c.capability): c.availability
                                  for c in status.capabilities}
        except Exception:
            slave_availability = None
    feature_report = _feature_report(_descriptor(master_id) if master_id else None,
                                     slave_descriptor, slave_availability)
    source_args = {"profile": source_profile} if source is not None else {}
    compatible_vla = _srv()._system0_vla_options(slave_id, **source_args)
    home_profile = source_profile or _srv().SYSTEM0_BY_ID.get(slave_id) or {}
    native_home = _native_home_rows(slave_descriptor)
    home_mode = None
    if native_home or "ReturnHome" in slave_descriptor.get("interfaces", []):
        home_mode = "rap"
    elif home_profile.get("joint_zero_available"):
        import joint_home
        home_mode = "platform" if joint_home.rows(slave_descriptor) else "rap"
    return {
        "ok": True,
        "selected": selected,
        "execution": slave_id,
        "execution_target": source.public_target() if isinstance(source, RunSource) else None,
        # 下一任务原生选择已移除（2026-11-14）：空闲时执行端恒为 System0 从端，
        # preview_target 仅为旧 Wire 保留的空字段。
        "preview_target": None,
        "execution_scope": "run" if isinstance(source, RunSource) else "legacy_bimanual",
        "execution_profile": (_srv()._system0_public_profile(source_profile) if source is not None else
                              _srv()._system0_public_profile(_srv().SYSTEM0_BY_ID[slave_id])
                              if slave_id in _srv().SYSTEM0_BY_ID else None),
        "feature_report": feature_report,
        "home_mode": home_mode,
        "home_duration_available": home_mode == "platform" or _home_duration_available(slave_descriptor),
        "selected_profile": {**_srv()._system0_public_profile(_srv().SYSTEM0_BY_ID[selected]),
                             "discovery_error": _srv().SYSTEM0_REGISTRY.errors.get(selected) or _srv().SYSTEM0_BY_ID[selected].get("discovery_error")},
        "options": [profile for profile in _srv()._system0_profiles_payload()
                    if (profile.get("connection") or {}).get("configured") or profile["id"] == selected],
        "selected_scene": (scene_runtime.get("selected_scene") if scene_runtime and
                           scene_runtime.get("scene_state") == "loading" else
                           _srv()._system0_selected_scene(slave_id)),
        "scene_options": _srv()._system0_scene_options(slave_id),
        "scene_runtime": scene_runtime,
        "machine": _srv()._system0_machine_snapshot(slave_id),
        "motion_addr": source.motion_addr if source is not None else _srv()._system0_motion_addr(slave_id),
        "media_stream_base": source.media_stream_base if source is not None else _srv()._system0_media_stream_base(slave_id),
        "camera_streams": (_system0_camera_streams(slave_id, execution_source=source)
                           if source is not None else _srv()._system0_camera_streams(slave_id)),
        "vla_backend": _srv()._system0_vla_backend(
            slave_id, saved_vla, use_compatible_default=True, **source_args),
        "vla_compatible_ids": [option["id"] for option in compatible_vla],
        "vla_compatibility": _system0_vla_compatibility(slave_id, **source_args),
        "gripper_reverse": gripper_reverse,
        **devices,
        "machines": machines,
        "teleop_features": _system0_teleop_features(devices, execution_source=source),
        "teleop_settings": dict(_srv()._system0.get("teleop") or {
            "input_mode": "handles", "input_role": "master"}),
        "updated_at": updated_at,
        "selection_error": (getattr(source, 'selection_error', '') if source is not None
                            else _system0_selection_error()) or None,
        "legacy_selection_error": _system0_selection_error() or None,
    }


def _system0_runtime_status():
    from google.protobuf.json_format import MessageToDict
    import motion_client
    key = _srv()._system0_observation_key()
    try:
        status = MessageToDict(motion_client.stub_raw(key[1]).status(timeout=3),
                               preserving_proto_field_name=True)
        if key != _srv()._system0_observation_key():
            return {"ok": False, "error": "system0 changed during status query"}, 409
        return {"ok": True, "selected": key[0], **status}, 200
    except _srv().grpc.RpcError as exc:
        return {"ok": False, "selected": key[0], "error": "Adapter status unavailable", "code": exc.code().name}, 503


def _system0_autosubscribe_master(devices, previous_master):
    """选定主端后自动订阅其双臂状态流；换主端时先清旧订阅。

    Runs inside the caller's _run_lock critical section so registry writes
    stay serialized with configure/remove; a restart re-subscribes from the
    persisted connection file.
    """
    registry = _srv().SYSTEM0_REGISTRY
    master_id = (devices.get("master") or {}).get("system0")
    previous = previous_master
    if previous and previous != master_id and previous in registry.connections:
        old = dict(registry.connections[previous])
        if old.get("input_targets"):
            old["input_targets"] = []
            registry.upsert(old)
    if not master_id or master_id not in registry.connections:
        return
    # A trusted provider's connection is owned by its manifest; selecting it as
    # master must not try to rewrite that manifest just to subscribe inputs.
    if master_id in getattr(registry, "_provider_ids", set()):
        return
    report = system0_requirements.match(
        (_srv().SYSTEM0_BY_ID.get(master_id) or {}).get("descriptor") or {}, "master")
    if not report["ok"] or not report["rate_hz"]:
        return
    connection = dict(registry.connections[master_id])
    connection.update(
        input_targets=report["state_targets"],
        input_rate_hz=report["rate_hz"])
    registry.upsert(connection)


PROBE_TIMEOUT_S = 3.0
PROBE_ATTEMPTS = 2

#: 握手失败的常见 gRPC 状态 -> 注册弹窗里的一句话解释。
_PROBE_STATUS_HINTS = {
    "DEADLINE_EXCEEDED": "探测超时：对端未在限定时间内完成 RAP 握手（链路慢或运行时忙）",
    "UNAVAILABLE": "连接不可达：端口未监听、被防火墙拦截或网络不通",
    "UNIMPLEMENTED": "端口在线但不是 RAP 服务：方法不存在（可能是旧 RPC 或别的服务）",
    "RESOURCE_EXHAUSTED": "对端 RAP 运行时繁忙或限流",
    "INTERNAL": "对端 RAP 运行时内部错误",
    "PERMISSION_DENIED": "对端拒绝访问",
    "UNAUTHENTICATED": "对端要求认证（RAP 目前走明文，不支持）",
}


def _probe_status(exc):
    """返回一次握手失败的 (gRPC 状态名, details)；非 gRPC 异常返回 (None, "")。"""
    import grpc

    if not isinstance(exc, grpc.RpcError):
        return None, ""
    code = exc.code() if callable(getattr(exc, "code", None)) else None
    name = getattr(code, "name", None) or type(exc).__name__
    details = exc.details() if callable(getattr(exc, "details", None)) else ""
    return name, (details or "").strip()


def _probe_retryable(exc):
    """只重试可能瞬时的失败；方法不存在/协议不认重试没有意义。"""
    import grpc

    if isinstance(exc, ValueError):  # 协议版本或契约校验：确定性失败
        return False
    if isinstance(exc, grpc.RpcError):
        name, _ = _probe_status(exc)
        return name in {"DEADLINE_EXCEEDED", "UNAVAILABLE", "INTERNAL", "UNKNOWN",
                        "RESOURCE_EXHAUSTED"}
    return False


def _probe_error_text(exc):
    """把一次握手失败翻成注册弹窗能看懂的短句（保留状态码与 details）。"""
    name, details = _probe_status(exc)
    if name:
        tail = f"{name}: {details}" if details else name
        hint = _PROBE_STATUS_HINTS.get(name)
        return f"{hint}（{tail}）" if hint else tail
    if isinstance(exc, ValueError):
        return str(exc)
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _probe_once(candidate):
    """单候选握手：RAP 的 Describe 是自描述能力清单，跨版本也能协商。

    超时 ``PROBE_TIMEOUT_S``；仅瞬时失败重试一次。返回 (description, error)。
    """
    import rap_discovery

    last_error = None
    for attempt in range(PROBE_ATTEMPTS):
        try:
            projected, native = rap_discovery.fetch_description(
                {"id": "probe", "motion_addr": candidate}, timeout=PROBE_TIMEOUT_S)
            return (native if native is not None else projected), None
        except Exception as exc:  # 网络/协议失败都归为该候选地址握不上手
            last_error = exc
            if attempt + 1 >= PROBE_ATTEMPTS or not _probe_retryable(exc):
                break
    return None, last_error


def _rap_address_key(address):
    """Compare endpoint spelling without resolving DNS or contacting RAP."""
    target = address.strip().removeprefix("rap://").removeprefix("http://").rstrip("/")
    try:
        endpoint = urlsplit("//" + target)
        host = endpoint.hostname
        if host is not None and endpoint.port is not None and not endpoint.path:
            try:
                host = str(ip_address(host))
            except ValueError:
                host = host.lower().rstrip(".")
            return host, endpoint.port
    except ValueError:
        pass
    return target, None


def _registered_rap_address(address):
    host = _srv()
    key = _rap_address_key(address)
    for system0_id, connection in host.SYSTEM0_REGISTRY.connections.items():
        existing = connection["motion_addr"]
        if _rap_address_key(existing) == key:
            label = (host.SYSTEM0_BY_ID.get(system0_id) or {}).get("label")
            device = {"id": system0_id, "label": label or connection.get("label") or system0_id,
                      "address": existing}
            return {"ok": False, "code": "already_registered", "duplicate_device": device,
                    "error": f"此 RAP 设备已添加：{device['label']}（{existing}）"}
    return None


def _system0_probe_payload(req):
    """注册弹窗的握手探针：State.Describe 只读、不落盘、不取锁。

    输入仅 host 或 host:port；无端口时依次尝试标准 50055 与本地 50054。
    每个候选超时 ``PROBE_TIMEOUT_S``，瞬时失败重试一次；错误文案带上
    gRPC 状态与可读原因，避免把超时/拒连误读成协议不兼容。
    """
    from google.protobuf.json_format import MessageToDict

    if (not isinstance(req, dict) or set(req) - {"address", "register_new"}
            or not isinstance(req.get("register_new", False), bool)):
        return {"ok": False, "error": "probe requires address and optional boolean register_new"}, 400
    register_new = req.get("register_new", False)
    address = req.get("address")
    if not isinstance(address, str):
        return {"ok": False, "error": "address must be a string"}, 400
    address = address.strip().removeprefix("rap://").removeprefix("http://").rstrip("/")
    if not address or any(ch.isspace() for ch in address):
        return {"ok": False, "error": "地址需为 host 或 host:port"}, 400
    has_port = ":" in address and not address.endswith("]")
    candidates = [address] if has_port else [f"{address}:{port}" for port in (50055, 50054)]
    errors = []
    for index, candidate in enumerate(candidates):
        if register_new and (duplicate := _registered_rap_address(candidate)):
            return duplicate, 409
        description, error = _probe_once(candidate)
        if description is None:
            errors.append(f"{candidate}：{_probe_error_text(error)}")
            remaining = candidates[index + 1:]
            if remaining and _probe_status(error)[0] == "DEADLINE_EXCEEDED":
                if register_new and (duplicate := _registered_rap_address(remaining[0])):
                    return duplicate, 409
                # 主机整体无响应时同主机换端口只是再等一轮超时；明确跳过。
                errors.append(f"（{candidate} 无响应，跳过同主机端口 {'、'.join(remaining)}）")
                break
            continue
        declaration = MessageToDict(description, preserving_proto_field_name=True)
        descriptor = {"runtime_id": description.runtime_id,
                      "protocol_version": description.protocol_version,
                      "rap_devices": declaration.get("devices", []),
                      "rap_capabilities": declaration.get("capabilities", [])}
        capabilities = []
        for cap in descriptor["rap_capabilities"]:
            definition = cap.get("definition") or {}
            semantics = definition.get("semantics") or {}
            capabilities.append({
                "instance_id": cap.get("instance_id", ""),
                "capability": cap.get("capability", ""),
                "kind": definition.get("kind", ""),
                "profile": definition.get("profile", ""),
                "summary": definition.get("summary", ""),
                "max_rate_hz": semantics.get("max_rate_hz"),
            })
        slave_match = system0_requirements.match(descriptor, "slave")
        if register_new and not slave_match["ok"] and description.protocol_version == "3":
            native = system0_devices.native_arm_execution_match({**descriptor, "rpc_service": "rap.v3.RAP"})
            if native and native["ok"]:
                slave_match = native
        return {
            "ok": True, "address": candidate, "runtime_id": description.runtime_id,
            "capabilities": capabilities,
            "master_match": system0_requirements.match(descriptor, "master"),
            "slave_match": slave_match,
            "master_follow_match": system0_requirements.match(descriptor, "master", follow=True),
            "gripper_supported": system0_requirements.gripper_supported(descriptor),
        }, 200
    return {"ok": False, "error": "；".join(errors) or "无候选地址"}, 200


def _persist_system0_binding(devices, *, slave_explicit):
    """Save a validated pair while the caller holds the run guard."""
    host = _srv()
    with host.SYSTEM0_LOCK:
        record = {**host._system0, **devices, "slave_explicit": slave_explicit,
                  "updated_at": host.time.time()}
        host.os.makedirs(host.os.path.dirname(host.SYSTEM0_PATH) or ".", exist_ok=True)
        host.json_store.write_json(host.SYSTEM0_PATH, record, fsync=True)
        host._system0.update(record)


def _system0_save_payload(system0_id, gripper_reverse=None, scene=None, master=None, slave=None, seed=None):
    with _srv()._SYSTEM0_INPUT_LOCK:
        if master is not None or slave is not None:
            # A stale form cannot edit the pair, and binding alone never
            # probes or activates a device.
            if system0_id != _srv()._system0_selected_id():
                return {"ok": False, "error": "System0 已改变，请刷新后保存主从设备"}, 409
            if scene is not None or gripper_reverse is not None or seed is not None:
                return {"ok": False, "error": "请单独保存主从设备配置"}, 400
            try:
                devices = system0_devices.merge_selection(_srv()._system0, _srv().SYSTEM0_BY_ID, master=master, slave=slave)
            except (ValueError, TypeError) as exc:
                return {"ok": False, "error": str(exc)}, 400
            if not _srv()._run_lock.acquire(blocking=False):
                return {"ok": False, "error": "busy: cannot change devices during a task"}, 409
            try:
                if _srv()._active.get("instruction") or _srv()._teleop_state.get("active"):
                    return {"ok": False, "error": "busy: system0 control is owned"}, 409
                previous_master = (_srv()._system0.get("master") or {}).get("system0")
                _persist_system0_binding(devices, slave_explicit=(
                    slave is not None or _srv()._system0.get("slave_explicit", "slave" in _srv()._system0)))
                _system0_autosubscribe_master(devices, previous_master)
                _system0_inputs_sync()
                if previous_master != (devices.get("master") or {}).get("system0"):
                    _srv()._clear_physical_button_events()
            except OSError as exc:
                return {"ok": False, "error": f"system0 write failed: {exc}"}, 500
            finally:
                _srv()._run_lock.release()
            return _srv()._system0_snapshot(), 200
        return _srv()._system0_activate_payload(system0_id, gripper_reverse, scene, **({"seed": seed} if seed is not None else {}))


def _system0_configure_payload(req):
    """Persist one adapter endpoint and refresh its Describe profile.

    Existing connection edits preserve the active executor. Explicit UI
    registration selects a newly discovered, execution-capable device under
    the same task guard. Discovery only reads the RAP declaration.
    """
    if not isinstance(req, dict):
        return {"ok": False, "error": "invalid json"}, 400
    if set(req) - {"system0", "id", "motion_addr", "role", "input_targets", "input_rate_hz",
                   "label", "legacy_profile", "media_stream_base", "register_new"}:
        return {"ok": False, "error": "unknown System0 connection fields"}, 400
    system0_id = str(req.get("system0") or req.get("id") or "").strip()
    register_new = req.get("register_new", False)
    if not isinstance(register_new, bool) or (register_new and system0_id):
        return {"ok": False, "error": "register_new requires an address without an existing ID"}, 400
    host = _srv()
    with host._SYSTEM0_INPUT_LOCK:
        guard = vars(host).get("_run_lock")
        if guard is not None and not guard.acquire(blocking=False):
            return {"ok": False, "error": "busy: cannot edit System0 during a task"}, 409
        try:
            if host._active.get("instruction") or host._teleop_state.get("active"):
                return {"ok": False, "error": "busy: system0 control is owned"}, 409
            if register_new:
                import trajectory_replay
                if getattr(host, "_home_operation", None) is not None or trajectory_replay.is_busy():
                    return {"ok": False, "error": "busy: system0 control is owned"}, 409
            return _configure_system0_locked(req, system0_id, register_new=register_new)
        finally:
            if guard is not None:
                guard.release()


def _configure_system0_locked(req, system0_id, *, register_new):
    if not system0_id:
        import hashlib
        address = req.get("motion_addr")
        if not isinstance(address, str) or not address.strip():
            return {"ok": False, "error": "请填写 RAP 地址 host:port"}, 400
        address = address.strip()
        if register_new and (duplicate := _registered_rap_address(address)):
            return duplicate, 409
        system0_id = next((key for key, connection in _srv().SYSTEM0_REGISTRY.connections.items()
                           if connection["motion_addr"] == address),
                          "rap-" + hashlib.sha256(address.encode()).hexdigest()[:12])
    raw = {
        "id": system0_id,
        "motion_addr": req.get("motion_addr", ""),
    }
    previous = _srv().SYSTEM0_REGISTRY.connections.get(system0_id, {})
    # 注册一台「机器」默认是执行端；输入机必须显式 role="input"（主端输入设备
    # 那条路走 /system0/inputs，不靠这个默认值）。旧实现默认 input，导致 UI 里
    # 直接注册的最新统一 RAP 机走输入校验 → "invalid RAP input description"。
    raw["role"] = req.get("role") or previous.get("role") or "executor"
    if raw["role"] == "input" or "input_targets" in req or "input_targets" in previous:
        raw["input_targets"] = req.get("input_targets", previous.get("input_targets", []))
        raw["input_rate_hz"] = req.get("input_rate_hz", previous.get("input_rate_hz", 5))
        try:
            validated = _srv().SYSTEM0_REGISTRY.validate_connection(raw)
            description = (_srv().SYSTEM0_BY_ID.get(system0_id) or {}).get("descriptor", {})
            if description.get("rap_capabilities") and previous.get("motion_addr") == raw["motion_addr"]:
                selected_targets(validated, description)
        except (ValueError, TypeError) as exc:
            return {"ok": False, "error": str(exc)}, 400
    for field in ("label", "legacy_profile", "media_stream_base"):
        if field in req or field in previous:
            raw[field] = req.get(field, previous.get(field))

    # A deployment without a registry file starts with the historical
    # address-only default.  First explicit configuration upgrades it to a
    # persistent sibling file next to system0.json.
    if _srv().SYSTEM0_REGISTRY.path is None:
        from pathlib import Path
        root = _srv().os.path.dirname(_srv().SYSTEM0_PATH) or "."
        _srv().SYSTEM0_REGISTRY.path = Path(root) / "system0-connections.json"
    try:
        connection = _srv().SYSTEM0_REGISTRY.upsert(raw)
    except (TypeError, ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}, 400

    try:
        profile = _srv()._discover_system0(system0_id)
    except ValueError as exc:
        # Never retain capabilities from an endpoint that just failed
        # discovery.  Keep the selected option visible but non-runnable.
        old = _srv().SYSTEM0_BY_ID.get(system0_id)
        if old is not None:
            import copy
            placeholder = copy.deepcopy(old)
        else:
            placeholder = {
                "id": system0_id,
                "label": connection.get("label") or system0_id,
                "kind": "unavailable",
                "summary": "Adapter discovery unavailable",
                "actuators": [],
                "teleop_available": False,
                "recording_available": False,
                "vendor_recording_available": False,
                "joint_zero_available": False,
                "hand_eye_available": False,
                "takeover_replay_available": False,
                "reset_before_run": False,
                "max_action_interpolation": 0,
                "action_chunk_alignment": False,
                "scenes": (),
            }
        placeholder.update(
            id=system0_id,
            label=connection.get("label") or placeholder.get("label") or system0_id,
            kind="unavailable",
            summary="Adapter discovery unavailable",
            actuators=[],
            reset_before_run=False,
            scene_switch_mode="none",
            scenes=(),
            max_action_interpolation=0,
            action_chunk_alignment=False,
            status="planned",
            descriptor_source="unavailable",
            discovery_error=str(exc),
            checks=(),
            descriptor={},
            connection={
                "motion_addr": connection["motion_addr"],
                "media_stream_base": connection.get("media_stream_base", ""),
                "configured": True,
            },
        )
        for flag in _srv().SYSTEM0_FLAGS:
            placeholder[flag] = False
        _srv()._install_adapter_profile(placeholder)
        _system0_inputs_sync()
        if system0_id == _srv()._system0_selected_id():
            _srv()._invalidate_system0_observations()
        snapshot = _srv()._system0_snapshot()
        snapshot.update({"ok": False, "configured": True, "connected": system0_id, "error": str(exc)})
        # The endpoint configuration itself is valid and persisted. Keep
        # this a successful HTTP response so the UI can immediately run
        # the read-only self-test and render the adapter error details.
        return snapshot, 200

    if system0_id == _srv()._system0_selected_id():
        _srv()._invalidate_system0_observations()
    selection_error = None
    if (register_new and connection.get("role") != "input"
            and system0_devices.device_option(profile, "slave")["available"]):
        devices = system0_devices.merge_selection(
            _srv()._system0, _srv().SYSTEM0_BY_ID, slave={"system0": system0_id})
        try:
            _persist_system0_binding(devices, slave_explicit=True)
        except OSError as exc:
            # The connection is already saved. Keep the previous binding and
            # report the selection failure without inviting a duplicate save.
            selection_error = str(exc)
    snapshot = _srv()._system0_snapshot()
    snapshot.update({"ok": True, "configured": True, "connected": system0_id})
    if selection_error is not None:
        snapshot["registration_selection_error"] = selection_error
    return snapshot, 200


def _system0_refresh_payload(req):
    """Re-describe exactly the chosen endpoint without promoting or switching it."""
    if not isinstance(req, dict) or set(req)-{'system0'}:
        return {'ok': False, 'error': 'refresh accepts only system0'}, 400
    key = req.get('system0') or _system0_execution_id()
    if not isinstance(key, str):
        return {'ok': False, 'error': 'system0 must be a connection ID'}, 400
    if key not in _srv().SYSTEM0_REGISTRY.connections:
        return {'ok': False, 'error': 'unknown RAP connection'}, 404
    if not _srv()._run_lock.acquire(blocking=False):
        return {'ok': False, 'error': 'busy: cannot refresh interfaces during a task'}, 409
    try:
        import trajectory_replay
        if (_srv()._active.get('instruction') or _srv()._teleop_state.get('active')
                or getattr(_srv(), '_home_operation', None) is not None or trajectory_replay.is_busy()):
            return {'ok': False, 'error': 'busy: system0 control is owned'}, 409
        _srv()._discover_system0(key)
        _srv()._invalidate_system0_observations()
        return {**_srv()._system0_snapshot(), 'ok': True, 'refreshed': key}, 200
    except (ValueError, OSError, _srv().grpc.RpcError) as exc:
        return {'ok': False, 'error': f'RAP interface refresh failed: {exc}'}, 503
    finally:
        _srv()._run_lock.release()


def _system0_activate_payload(system0_id, gripper_reverse=None, scene=None, seed=None):
    if seed is not None:
        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= 2147483647:
            return {"ok": False, "error": "seed must be an integer in [0, 2147483647]"}, 400
        profile = _srv().SYSTEM0_BY_ID.get(system0_id, {})
        if scene is None or not profile.get("scene_seed_available"):
            return {"ok": False, "error": "selected simulator does not support scene seed selection"}, 400
    if scene is None and isinstance(system0_id, str) and not system0_devices.execution_supported(_srv().SYSTEM0_BY_ID.get(system0_id, {})):
        # "刷新平台接口" re-describes the current execution endpoint; when that
        # endpoint is the selected input/slave it is a refresh, not a request to
        # promote the input machine to the main executor.
        if ((_srv()._system0.get("slave") or {}).get("system0") == system0_id):
            return _srv()._system0_snapshot(), 200
        return {"ok": False, "error": "输入端不能设为主执行 System0"}, 400
    import trajectory_replay
    if trajectory_replay.is_busy():
        return {"ok": False, "error": "busy: replay control has not been released"}, 409

    if not isinstance(system0_id, str) or system0_id not in _srv().SYSTEM0_REGISTRY.connections:
        return _srv()._system0_save_legacy_payload(system0_id, gripper_reverse, scene)
    # Serialize discovery/activation with reset, runs and other switches. Never
    # mutate active capabilities while an execution loop owns the old snapshot.
    guard = vars(_srv()).get("_run_lock")
    if guard is not None and not guard.acquire(blocking=False):
        return {"ok": False, "error": "busy: cannot activate system0 during a task"}, 409
    old_profile = _srv().SYSTEM0_BY_ID[system0_id]
    try:
        if (_srv()._active.get("instruction") or _srv()._teleop_state.get("active")):
            return {"ok": False, "error": "busy: system0 control is owned"}, 409
        # Scene reset uses this already validated execution connection. A full
        # re-discovery can fail on a WHEP publisher still warming from the last
        # reset; media readiness is not permission to select a native scene.
        # The command gateway independently checks the live endpoint/bindings.
        if scene is None:
            _srv()._discover_system0(system0_id)
        profile = _srv().SYSTEM0_BY_ID[system0_id]
        if scene is None and not system0_devices.execution_supported(profile):
            if ((_srv()._system0.get("slave") or {}).get("system0") == system0_id):
                return _srv()._system0_snapshot(), 200
            return {"ok": False, "error": "输入端不能设为主执行 System0"}, 400
        if gripper_reverse is not None and not isinstance(gripper_reverse, bool):
            return {"ok": False, "error": "gripper_reverse must be boolean"}, 400
        if scene is not None and (not isinstance(scene, str) or scene not in
                {item["id"] for item in profile.get("scenes", ())}):
            return {"ok": False, "error": "unknown scene"}, 400
        if scene is not None and profile.get("scene_switch_mode") in ("restart", "hot"):
            selected_scene = next(item for item in profile["scenes"] if item["id"] == scene)
            if selected_scene.get("available") is False:
                return {"ok": False, "error": selected_scene.get("unavailable_reason", "scene unavailable")}, 400
            # Switching a non-selected backend from a stale browser is forbidden.
            if system0_id != _system0_execution_id():
                return {"ok": False, "error": "System0 已改变，请刷新后切换场景"}, 409
            old_scene = profile.get("descriptor", {}).get("selected_scene")
            def execute_scene_change():
                import time
                deadline = time.monotonic() + 1200
                status = _adapter_scene_call(system0_id, "SelectScene", {"scene": scene, **({"seed": seed} if seed is not None else {})})
                # Some adapters acknowledge reset before the native world is
                # ready. Observe that same operation; never submit reset again.
                while True:
                    if not status.get("ok") or status.get("scene_state") == "failed" or status.get("error"):
                        raise RuntimeError(status.get("error") or "scene reset failed")
                    if status.get("ready") or status.get("scene_state") == "ready":
                        if (status.get("current_scene") or status.get("selected_scene") or scene) != scene:
                            raise RuntimeError("native reset completed in a different scene")
                        status = {**status, "ready": True}
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError("scene reset did not confirm readiness within 1200 seconds")
                    time.sleep(.5)
                    status = _adapter_scene_call(system0_id, "Status")
                with _srv().SYSTEM0_LOCK:
                    profile["descriptor"]["selected_scene"] = scene
                    _srv()._system0.setdefault("scene_by_system0", {})[system0_id] = scene
                    _srv()._system0["updated_at"] = _srv().time.time()
                _srv()._invalidate_system0_observations()
                return status
            # Transfer the already-held admission lock to the background owner.
            # Exactly one native reset runs; neither HTTP timeout nor closing
            # the browser can release its control or data-plane fences.
            release = guard.release if guard is not None else (lambda: None)
            operation = _scene_changes().begin(system0_id, scene, seed, old_scene,
                                               execute_scene_change, release)
            guard = None
            snapshot = _srv()._system0_snapshot()
            return {**snapshot, "accepted": True, "selected_scene": scene,
                    "scene_runtime": _scene_changes().status(system0_id) or operation}, 202
        if scene is not None:
            return {"ok": False, "error": "selected RAP machine does not declare scene switching"}, 400
        health = _srv()._system0_deps(system0_id)["health"]()
        degraded_reasons = []
        if not health.get("healthy") or not health.get("robot_ready") or health.get("busy"):
            # 功能优先：整机 Health 不 ready 时，只要执行所需 state/action/camera
            # 能力在 GetStatus 中可用，就允许以 degraded 方式激活；缺的能力如实上报。
            try:
                stub = _srv().motion_client.stub(_srv()._system0_motion_addr(system0_id))
                status = stub.status(timeout=3)
                availability = {(c.instance_id, c.capability): c.availability
                                for c in status.capabilities}
                from system0_features import live_activation_ready
                ready, missing = live_activation_ready(profile.get("descriptor") or {}, availability)
            except Exception:
                ready, missing = False, ["capability status unavailable"]
            if not ready:
                detail = str(health.get("error") or "").strip()
                reason = "target adapter is not ready or is busy"
                if detail:
                    reason = f"{reason}: {detail[:400]}"
                raise ValueError(reason)
            degraded_reasons = [f"whole-runtime health not ready: {health.get('error') or 'degraded'}",
                                *[f"missing capability: {item}" for item in missing]]
        # The outer guard owns the switch; the legacy persistence helper must
        # not attempt to acquire the same non-reentrant lock a second time.
        payload, code = _srv()._system0_save_legacy_payload(system0_id, gripper_reverse, scene, _guard_held=True)
        if code != 200:
            _srv().SYSTEM0_BY_ID[system0_id] = old_profile
        else:
            _srv()._invalidate_system0_observations()
            if degraded_reasons and isinstance(payload, dict):
                payload = {**payload, "degraded": True, "degraded_reasons": degraded_reasons}
        return payload, code
    except _srv().grpc.RpcError as exc:
        code = 409 if exc.code() in (_srv().grpc.StatusCode.FAILED_PRECONDITION,
                                    _srv().grpc.StatusCode.ABORTED) else 503
        return {"ok": False, "error": exc.details() or "scene service unavailable"}, code
    except Exception as exc:
        _srv().SYSTEM0_BY_ID[system0_id] = old_profile
        return {"ok": False, "error": f"System0 activation failed: {exc}"}, 503
    finally:
        if guard is not None:
            guard.release()


def _system0_save_legacy_payload(system0_id, gripper_reverse=None, scene=None, _guard_held=False):
    selected = str(system0_id or "").strip()
    if selected not in _srv().SYSTEM0_BY_ID:
        return {"ok": False, "error": f"unknown system0: {selected}",
                "options": _srv()._system0_profiles_payload()}, 400
    profile = _srv().SYSTEM0_BY_ID[selected]
    if not system0_devices.execution_supported(profile):
        if ((_srv()._system0.get("slave") or {}).get("system0") == selected):
            return _srv()._system0_snapshot(), 200
        return {"ok": False, "error": "输入端不能设为主执行 System0"}, 400
    connection = profile.get("connection") or {}
    if (
        profile.get("descriptor_source") == "unconfigured"
        or (profile.get("descriptor_source") == "unavailable"
            and not connection.get("configured"))
    ):
        return {
            "ok": False,
            "error": "当前 System0 尚未配置可用的 motion gRPC 地址，请先保存配置并通过自检",
            "options": _srv()._system0_profiles_payload(),
        }, 409
    with _srv().SYSTEM0_LOCK:
        current_selected = _srv()._system0["system0"]
        current_reverse = bool(_srv()._system0.get("gripper_reverse", False))
        current_scenes = dict(_srv()._system0.get("scene_by_system0") or {})
        current_devices = system0_devices.merge_selection(_srv()._system0)
        slave_explicit = _srv()._system0.get('slave_explicit', 'slave' in _srv()._system0)
    if gripper_reverse is not None and not isinstance(gripper_reverse, bool):
        return {"ok": False,
                "error": "gripper_reverse must be boolean"}, 400
    scene_options = _srv()._system0_scene_options(selected)
    scene_ids = {str(item.get("id") or "") for item in scene_options}
    requested_scene = None if scene is None else str(scene).strip()
    if scene is not None and (not requested_scene or requested_scene not in scene_ids):
        return {
            "ok": False,
            "error": f"unknown scene for {selected}: {requested_scene}",
            "scene_options": scene_options,
        }, 400
    scene_by_system0 = dict(current_scenes)
    target_scene = requested_scene
    if scene_options and target_scene is None:
        saved = str(scene_by_system0.get(selected) or "")
        target_scene = saved if saved in scene_ids else str(scene_options[0]["id"])
    if target_scene is not None:
        scene_by_system0[selected] = target_scene
    current_scene = _srv()._system0_selected_scene(current_selected)
    scene_changed = selected == current_selected and target_scene != current_scene
    run_guard = None
    if (selected != current_selected or scene_changed) and not _guard_held:
        run_guard = vars(_srv()).get("_run_lock")
        if run_guard is not None and not run_guard.acquire(blocking=False):
            return {"ok": False,
                    "error": "busy: cannot switch system0 while a task is active"}, 409
    next_devices = {**current_devices}
    if not slave_explicit:
        next_devices['slave'] = {'system0': selected}
    record = {
        "system0": selected,
        'slave_explicit': slave_explicit,
        "gripper_reverse": (
            current_reverse if gripper_reverse is None else gripper_reverse),
        "scene_by_system0": scene_by_system0,
        **next_devices,
        "updated_at": _srv().time.time(),
    }
    marker_for = getattr(
        _srv().SYSTEM0_REGISTRY, "provider_selection_marker", None)
    provider_marker = marker_for(selected) if callable(marker_for) else None
    if provider_marker:
        # Explicit activation is the only place that mints this marker.  It is
        # a non-secret fingerprint, so a later missing/disabled/changed provider
        # fails closed instead of silently selecting the env/default adapter.
        record["provider"] = provider_marker
    old_record = {
        "system0": current_selected,
        "gripper_reverse": current_reverse,
        "scene_by_system0": current_scenes,
        **current_devices,
        "updated_at": _srv()._system0.get("updated_at"),
    }
    if isinstance(_srv()._system0.get("provider"), dict):
        old_record["provider"] = dict(_srv()._system0["provider"])
    old_motion_addr = _srv()._system0_motion_addr(current_selected)
    settings_before = _srv()._settings_snapshot()
    routed_vla = _srv()._system0_vla_backend(
        selected, settings_before.get("vla_backend"))
    with _srv().SYSTEM0_LOCK:
        try:
            # The context store writes native_context under the same process
            # lock.  Read the latest record here so a concurrent select/clear
            # cannot be overwritten by this legacy writer, and preserve fields
            # this activate path does not own.
            latest = _srv().json_store.read_dict(_srv().SYSTEM0_PATH)
            if isinstance(latest, dict):
                if "native_context" in latest:
                    record["native_context"] = copy.deepcopy(
                        latest["native_context"])
                    old_record["native_context"] = copy.deepcopy(
                        latest["native_context"])
                for key, value in latest.items():
                    if key not in record and key != "provider":
                        record[key] = copy.deepcopy(value)
            _srv().os.makedirs(
                _srv().os.path.dirname(_srv().SYSTEM0_PATH) or ".",
                exist_ok=True)
            # 原子写收敛 json_store：序列化参数逐字一致，fsync=True 保住旧内联块
            # 的 flush+fsync 落盘强度。
            _srv().json_store.write_json(_srv().SYSTEM0_PATH, record, fsync=True)
            if routed_vla:
                with _srv().SETTINGS_LOCK:
                    _srv()._settings["vla_backend"] = routed_vla
                    _srv()._write_settings(dict(_srv()._settings))
            # Switching from a provider-owned endpoint to an explicitly
            # configured connection also retires its in-memory marker. Later
            # master/slave context saves must not restore the old fingerprint.
            if "provider" not in record:
                _srv()._system0.pop("provider", None)
            _srv()._system0.update(record)
        except OSError as exc:
            # Keep the two persistent selectors coherent: a partial switch must
            # not leave System0 and VLA pointing at different environments.
            try:
                _srv().json_store.write_json(
                    _srv().SYSTEM0_PATH, old_record, fsync=True)
                with _srv().SETTINGS_LOCK:
                    _srv()._settings.clear()
                    _srv()._settings.update(settings_before)
                    _srv()._write_settings(dict(_srv()._settings))
            except OSError:
                pass
            return {"ok": False, "error": f"system0 write failed: {exc}"}, 500
        finally:
            if run_guard is not None:
                run_guard.release()
    # A successful explicit activate/select is the controlled recovery path.
    setattr(_srv(), "SYSTEM0_SELECTION_ERROR", None)
    if selected != current_selected or scene_changed:
        # All hot paths resolve the selected address dynamically.  Drop only
        # the old endpoint channel and the dedicated replay sender so no idle
        # long-lived client can remain attached to the previous System 0.
        _srv().motion_client.reset(old_motion_addr)
        _srv()._invalidate_system0_observations()
        _srv()._takeover_replay_axis_sender_stop()
    return _srv()._system0_snapshot(), 200


def _system0_deps(system0_id=None):
    """真实 gRPC 探测注入（system0.run_selftest 的 deps；测试改注入 fake）。

    Read-only health/state closures stay available during a selection fault:
    the existing activate entry must be able to probe the candidate before the
    user explicitly reselects it.  Motion/admission gates are separate.
    """
    selected = system0_id or _system0_execution_id()
    profile = _srv().SYSTEM0_BY_ID.get(selected, {})
    if not system0_devices.execution_supported(profile):
        cap = profile["descriptor"]["rap_capabilities"][0]
        target = {"instance_id": cap["instance_id"], "capability": cap["capability"]}
        return {"input_read": lambda: _srv()._system0_inputs.read_once(selected, [target])}
    # An explicit candidate has just been registered/discovered. Read-only
    # probes must use that connection even if its previous selection marker
    # is invalid; write/admission resolution stays fenced until activation.
    connection = _srv().SYSTEM0_REGISTRY.connections.get(selected, {})
    motion_addr = (connection.get("motion_addr") if system0_id else None) or _srv()._system0_motion_addr(system0_id)

    def system_stub(timeout):
        return _srv().motion_client.stub(motion_addr), timeout

    def health():
        stub, timeout = system_stub(timeout=3.0)
        h = stub.Health(_srv().HealthRequest(), timeout=timeout)
        return {
            "healthy": bool(h.healthy),
            "version": h.version,
            "backend": h.backend,
            "robot_ready": bool(h.robot_ready),
            "busy": bool(h.busy),
            "error": h.error,
        }

    def feature_ready():
        """功能级就绪：用于整机 Health 降级时判断执行所需能力是否可用。"""
        stub, timeout = system_stub(timeout=3.0)
        status = stub.status(timeout=timeout)
        availability = {(c.instance_id, c.capability): c.availability
                        for c in status.capabilities}
        from system0_features import live_activation_ready
        descriptor = (_srv().SYSTEM0_BY_ID.get(selected) or {}).get("descriptor") or {}
        return live_activation_ready(descriptor, availability)

    def get_state():
        stub, timeout = system_stub(timeout=3.0)
        rs = stub.GetState(_srv().GetStateRequest(), timeout=timeout)
        return {
            "timestamp_unix_ms": int(rs.timestamp_unix_ms),
            "backend": rs.backend,
            "busy": bool(rs.busy),
            "error": rs.error,
            "left_joints": len(rs.left.joints_pos),
            "right_joints": len(rs.right.joints_pos),
            "left_pose": len(rs.left.end_pose),
            "right_pose": len(rs.right.end_pose),
        }

    def get_obs():
        stub, timeout = system_stub(timeout=6.0)
        obs = stub.GetObs(_srv().GetObsRequest(rgb_only=True), timeout=timeout)
        return {"views": {stream_id: len(getattr(obs, stream_id).data)
                          for stream_id in _srv()._CAMERA_VIEW_FIELDS}}

    def platform_teleop_active():
        with _srv()._state_lock:
            return bool(_srv()._teleop_state["active"])

    return {
        "feature_ready": feature_ready,
        "health": health,
        "get_state": get_state,
        "get_obs": get_obs,
        "teleop_query": lambda: _srv()._rap_teleop_status(),
        "platform_teleop_active": platform_teleop_active,
    }


def _system0_selftest_payload(system0_id):
    selected = str(system0_id or "").strip() or _system0_execution_id()
    try:
        return _srv()._system0_run_selftest(selected, _srv()._system0_deps(selected)), 200
    except ValueError as exc:
        return {"ok": False, "error": str(exc),
                "options": _srv()._system0_profiles_payload()}, 400


def _interactive_episode_budget(description, state):
    budget = description.get('episode_budget') or {}
    fields = (description.get('reset_options') or {}).get('properties') or {}
    disable, limit = budget.get('disable_option'), budget.get('limit_option')
    if (budget.get('unit') != 'native_control_steps' or budget.get('applies_to') != 'new_episode'
            or fields.get(disable, {}).get('type') != 'boolean'):
        return None
    current = state.get(budget.get('current_state_field'))
    default = state.get(budget.get('default_state_field'))
    rule = fields.get(limit) or {}
    if (current != default and isinstance(current, (int, float)) and not isinstance(current, bool)
            and rule.get('type') == 'integer' and rule.get('minimum', 1) <= current
            <= rule.get('maximum', (1 << 53)-1) and int(current) == current):
        return {limit: int(current)}
    return {disable: True}


def _reset_simulation_before_run(system0_id, *, motion_addr=None, profile=None, execution_source=None,
                                 reset_options=None, expected_episode_id=None, interactive=False):
    """Reset the selected simulation using RAP Env, fenced by episode ID."""
    if (profile is None or motion_addr is None) and _system0_selection_error():
        raise ValueError(
            "System0 选择已失效，已拒绝仿真重置；请在 /system0 显式重选")
    import motion_client
    if profile is None:
        profile = _srv().SYSTEM0_BY_ID.get(system0_id, {})
    address = (_srv()._system0_motion_addr(system0_id)
               if motion_addr is None else motion_addr)
    if execution_source is None and (profile is None or motion_addr is None):
        from data_sources.selected_read_source import read_source
        execution_source = read_source(_srv(), system0_id)
    if execution_source is not None:
        from data_sources.run_source import _freeze
        if profile is not None and execution_source.profile != _freeze(profile):
            raise ValueError("reset source profile differs from admission")
        address = execution_source.motion_addr
    elif motion_addr is not None and profile is not None:
        from data_sources.run_source import DeviceSource
        execution_source = DeviceSource.capture(
            machine_id=system0_id, motion_addr=motion_addr,
            media_stream_base=profile.get("media_stream_base", ""), profile=profile)
    if not str(address or "").strip():
        raise ValueError("no selected RAP execution endpoint")
    transport = motion_client.stub_raw(address)
    state = transport.env_read("GetState")
    if expected_episode_id is not None and expected_episode_id != state['episode_id']:
        raise ValueError('仿真回合已改变，请重新打开重置设置')
    declared_env = (profile.get('descriptor') or {}).get('env') or {}
    if reset_options is None and interactive and declared_env.get('episode_budget'):
        reset_options = _interactive_episode_budget(transport.env_read('Describe'), state)
    reset_args = {'options': reset_options} if reset_options is not None else {}
    source_args = {}
    if execution_source is not None:
        operation_record = execution_source.operation_record()
        if operation_record["bindings"]:
            source_args["expected_source"] = operation_record
    timeout=float(profile.get("reset_timeout_s") or 300)
    service=getattr(_srv(),'_command_service',None)
    if service is None:
        transport.env_reset(expected_episode_id=state['episode_id'],timeout=timeout,**source_args,**reset_args)
        return
    # Private admission pins belong to the gateway credential, not gRPC kwargs.
    # A short scoped owner also fences reset against every other motion source.
    import grpc
    from cerebellum_robot.rap_transport import RapTransport
    pins={address:source_args['expected_source']} if source_args else {}
    credential=service.worker_environment({address},expected_sources=pins)
    owner=credential['CEREBELLUM_COMMAND_OWNER']
    reservation=None
    failure=None
    try:
        reservation=service.reserve_worker(owner,with_tokens=True)
        routing={'owner':owner,'token':credential['CEREBELLUM_COMMAND_TOKEN'],
                 'env_endpoint':service.endpoints[2]}
        with grpc.insecure_channel(address) as channel:
            scoped=RapTransport(channel,address=address,command_routing=routing)
            try:
                scoped.env_reset(expected_episode_id=state['episode_id'],timeout=timeout,**reset_args)
            finally:
                scoped.env.close()
                scoped.motion.close()
    except Exception as exc:
        failure=exc
        raise
    finally:
        errors=service.revoke_worker(owner,reservation_token=reservation)
        if errors:
            detail=f'simulation reset control release unconfirmed: {errors}'
            if failure is not None:
                detail=f'{type(failure).__name__}: {failure}; {detail}'
            raise RuntimeError(detail) from failure


def _system0_reset_payload(system0_id, scene=None, *, options=None, expected_episode_id=None):
    """Reset only the selected simulator, serialized with runs and switches.

    The browser sends its expected selection so a stale tab cannot reset a
    different environment. Never route this operation to physical hardware.
    """
    if not isinstance(system0_id, str) or system0_id not in _srv().SYSTEM0_BY_ID:
        return {"ok": False, "error": "请选择有效的仿真 System 0"}, 400
    profile = _srv().SYSTEM0_BY_ID[system0_id]
    if ((options is not None and not isinstance(options, dict))
            or (expected_episode_id is not None and (not isinstance(expected_episode_id, str) or not expected_episode_id))):
        return {'ok': False, 'error': '重置参数或回合标识无效'}, 400
    if profile.get("discovery_error") or system0_id in _srv().SYSTEM0_REGISTRY.errors:
        return {"ok": False, "error": "System0 discovery unavailable; refresh interfaces before reset"}, 503
    descriptor = profile.get("descriptor") or {}
    native_reset = (
        descriptor.get("rpc_service") == "rap.v3.RAP"
        and bool(descriptor.get("env"))
        and any(device.get("type") == "simulation" for device in descriptor.get("rap_devices", ()))
        and any(
            cap.get("instance_id") == "environment" and cap.get("capability") == "reset"
            and cap.get("definition", {}).get("access") == "write"
            and cap["definition"].get("profile", "").startswith("rap://management/environment/reset/")
            for cap in descriptor.get("rap_capabilities", ())
        )
    )
    if (profile.get("status") != "deployed"
            or not (profile.get("kind") == "simulation" or native_reset)
            or not (profile.get("reset_available") or profile.get("reset_before_run"))):
        return {"ok": False, "error": "当前 System 0 不支持仿真重置"}, 400
    if not _srv()._run_lock.acquire(blocking=False):
        return {"ok": False, "error": "任务或重置正在进行，请结束后再重置场景"}, 409
    try:
        if system0_id != _srv()._system0_selected_id():
            return {"ok": False, "error": "System 0 已切换，请刷新后再重置"}, 409
        selected_scene = _srv()._system0_selected_scene(system0_id)
        if scene is not None and scene != selected_scene:
            return {"ok": False, "error": "场景已切换，请刷新后再重置"}, 409
        with _srv()._state_lock:
            occupied = (_srv()._active["instruction"] is not None
                        or _srv()._teleop_state["active"])
        if occupied:
            return {"ok": False, "error": "执行层正在使用中，请停止任务或遥操后再重置"}, 409
        reset_args = {}
        if options is not None:
            # The environment owns its options; never accept a setting just
            # because another simulator uses the same field name.
            import motion_client
            from jsonschema import Draft202012Validator
            try:
                description = motion_client.stub_raw(_srv()._system0_motion_addr(system0_id)).env_read('Describe')
                schema = description.get('reset_options', {'type': 'object', 'additionalProperties': False})
                invalid = next(Draft202012Validator(schema).iter_errors(options), None)
            except Exception as exc:
                return {'ok': False, 'error': f'无法读取仿真重置能力：{type(exc).__name__}: {exc}'}, 503
            if invalid:
                return {'ok': False, 'error': f'当前仿真不接受重置设置：{invalid.message}'}, 400
            reset_args['reset_options'] = options
        if expected_episode_id is not None:
            reset_args['expected_episode_id'] = expected_episode_id
        try:
            _srv()._reset_simulation_before_run(system0_id, **reset_args)
        except ValueError as exc:
            return {'ok': False, 'error': str(exc)}, 409
        except Exception as exc:
            return {"ok": False,
                    "error": f"仿真重置失败：{type(exc).__name__}: {exc}"}, 503
        _srv()._invalidate_system0_observations()
        return {"ok": True, "system0": system0_id, "scene": selected_scene,
                "detail": "Env.Reset 已完成，机器人和物体已恢复初始状态。"}, 200
    finally:
        _srv()._run_lock.release()
