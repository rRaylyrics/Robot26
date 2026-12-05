"""Project RAP capabilities onto the platform's task/UI model.

This model describes available platform operations, not additional wire RPCs.
The original RAP capability definitions are included without modification.
"""
from urllib.parse import urljoin, urlsplit

import grpc
from google.protobuf.json_format import MessageToDict
from cerebellum_robot.rap_transport import ALL_ARMS, SLAVE_ARMS, RapTransport, capability_key
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_desktop import STATE_PROFILES, RGB_PROFILE, action_profiles


def attach_rgb_streams(connection, description, cameras, timeout=3):
    """Read adapter-owned preview URLs once during capability discovery."""
    devices = {device.instance_id: device for device in description.devices}
    by_id = {cap.instance_id: _camera_slot(cap, devices)
             for cap in description.capabilities
             if cap.capability == "rgb_stream" and cap.definition.kind == "state"}
    by_slot = {camera['id']: camera for camera in cameras}
    declared = set()
    for cap in description.capabilities:
        slot = by_id.get(cap.instance_id) if cap.capability == 'rgb_stream' else None
        if slot not in by_slot:
            continue
        for channel in cap.channels:
            if channel.transport != 'whep':
                continue
            endpoint = channel.endpoint
            host = urlsplit('//' + connection['motion_addr']).hostname
            host = f'[{host}]' if ':' in host else host
            base = connection.get('media_stream_base') or f'http://{host}:{channel.port}/'
            url = urljoin(base.rstrip('/')+'/', endpoint)
            parsed = urlsplit(url)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname:
                raise ValueError('unsupported RAP rgb_stream channel')
            by_slot[slot]['whep_url'] = url
            declared.add(cap.instance_id)
            break
    targets = [pb.TargetRef(instance_id=ident, capability='rgb_stream')
               for ident, slot in by_id.items() if slot is not None and ident not in declared]
    if not targets:
        return
    with grpc.insecure_channel(connection["motion_addr"]) as channel:
        # Descriptor metadata is native control-plane state. Routing this read
        # through managed observations makes cold discovery depend on an
        # installed platform service before it can even be activated.
        transport = RapTransport(channel, metrics_peer=connection["motion_addr"])
        call = transport.state.Read(pb.ReadRequest(mode=pb.ONCE, targets=targets), timeout=timeout)
        try:
            frame = next(call)
        except grpc.RpcError as exc:
            if exc.code() in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
                return  # Preview can start later; the declared RGB slots remain usable.
            raise
        finally:
            call.cancel()
    by_slot = {camera["id"]: camera for camera in cameras}
    for sample in frame.samples:
        value = MessageToDict(sample.values)
        if value.get("transport") == "whep" and "endpoint" in value:
            # Desktop V3 publishes a relative native endpoint plus its port.
            # A declared unavailable preview still permits ordinary RAP RGB.
            if value.get("ready") is False:
                continue
            endpoint = value.get("endpoint")
            port = value.get("port")
            if (not isinstance(endpoint, str) or not endpoint.startswith("/")
                    or endpoint.startswith("//") or ".." in endpoint.split("/")
                    or not isinstance(port, (int, float)) or isinstance(port, bool)
                    or int(port) != port or not 0 < port < 65536):
                raise ValueError("invalid RAP WHEP endpoint descriptor")
            host = urlsplit("//" + connection["motion_addr"]).hostname
            host = f"[{host}]" if ":" in host else host
            slot = by_id.get(sample.target.instance_id)
            if sample.target.capability != 'rgb_stream' or slot is None:
                raise ValueError("unsupported RAP rgb_stream descriptor")
            base = connection.get('media_stream_base') or f"http://{host}:{int(port)}/"
            by_slot[slot]['whep_url'] = urljoin(base, endpoint)
            continue
        url = urlsplit(value.get("url", ""))
        field = {("http", "mjpeg"): "mjpeg_url", ("whep", "h264"): "whep_url"}.get(
            (value.get("transport"), value.get("encoding")))
        slot = by_id.get(sample.target.instance_id)
        if (sample.target.capability != "rgb_stream" or slot is None
                or field is None
                or url.scheme not in ("http", "https") or not url.hostname):
            raise ValueError("unsupported RAP rgb_stream descriptor")
        by_slot[slot][field] = value["url"]


_CAMERA_ROLE_SLOTS = {
    "primary_front_view": "camera_front", "front_view": "camera_front",
    "head": "camera_front", "front": "camera_front", "face": "camera_front",
    "left_wrist_view": "camera_left", "left_wrist": "camera_left",
    "right_wrist_view": "camera_right", "right_wrist": "camera_right",
    "external_left": "camera_front", "external_right": "camera_right",
}
_CAMERA_SLOT_ROLES = {"camera_front": "head", "camera_left": "left_wrist",
                      "camera_right": "right_wrist"}
_CAMERA_SLOT_ORDER = ("camera_front", "camera_left", "camera_right")


def _camera_slot(cap, devices=None):
    """Infer a canonical slot from declared device/capability semantics."""
    semantics = {}
    device = (devices or {}).get(cap.instance_id)
    message = getattr(device, "semantics", None) if device is not None else None
    if message is not None:
        semantics.update(MessageToDict(message))
    semantics.update(MessageToDict(cap.definition.semantics))
    declared = semantics.get("role") or semantics.get("view")
    if isinstance(declared, list):
        declared = next((item for item in declared if isinstance(item, str)), None)
    if isinstance(declared, str):
        slot = _CAMERA_ROLE_SLOTS.get(declared)
        if slot:
            return slot
    token = cap.instance_id.rsplit(".", 1)[-1].lower()
    if "left" in token or token in ("wrist_left", "wrist1"):
        return "camera_left"
    if "right" in token or token in ("wrist_right", "wrist2"):
        return "camera_right"
    if "front" in token or "face" in token or "head" in token:
        return "camera_front"
    return None


def normalize_cameras(connection, description, *, profiles, timeout=3):
    """Project 1..3 RGB observations onto the platform's canonical slots.

    A machine with only one camera is a valid device: its only RGB observation
    becomes ``camera_front`` (the platform's default/primary stream). A machine
    with two or three cameras is assigned to front/left/right by declared role
    or instance name, preserving the adapter's original ``stream_id`` so RAP
    preview frames still address the source capability.
    """
    host = urlsplit("//" + connection["motion_addr"]).hostname
    if ":" in host:
        host = f"[{host}]"
    candidates = []
    for cap in description.capabilities:
        definition = cap.definition
        if (definition.kind != "observation" or cap.capability != "rgb"
                or definition.profile not in profiles):
            continue
        if not (cap.instance_id.startswith("camera.") or cap.instance_id == "camera"):
            continue
        candidates.append(cap)
    if not candidates:
        raise ValueError("RAP execution contract requires at least one RGB camera")

    if len(candidates) == 1:
        slots = {"camera_front": candidates[0]}
    else:
        slots = {}
        devices = {device.instance_id: device for device in description.devices}
        for cap in candidates:
            slot = _camera_slot(cap, devices)
            if slot is None or slot in slots:
                slot = next((name for name in _CAMERA_SLOT_ORDER if name not in slots), None)
            if slot is None:
                break
            slots[slot] = cap
        if "camera_front" not in slots:
            # A head/front view is the primary observation for VLA and grounding;
            # promote the first camera if the adapter named none of them front.
            first = candidates[0]
            slots = {name: cap for name, cap in slots.items() if cap is not first}
            slots["camera_front"] = first

    cameras = []
    devices = {device.instance_id:device for device in description.devices}
    for slot in _CAMERA_SLOT_ORDER:
        cap = slots.get(slot)
        if cap is None:
            continue
        camera = {"id": slot, "role": _CAMERA_SLOT_ROLES[slot],
                  "label": cap.definition.summary or slot,
                  "stream_id": slot}
        device = devices.get(cap.instance_id)
        if device is not None:
            device_semantics=getattr(device,'semantics',None)
            facts = MessageToDict(device_semantics) if device_semantics is not None else {}
            side = facts.get('side')
            parent = devices.get(device.parent_id)
            if not side and parent is not None:
                parent_semantics=getattr(parent,'semantics',None)
                side = (MessageToDict(parent_semantics).get('side')
                        if parent_semantics is not None else None)
            prefix = {'left':'左','right':'右'}.get(side,'')
            if facts.get('mount') == 'external':
                camera['label'] = prefix+'侧外部相机' if prefix else '外部相机'
            elif facts.get('mount') == 'wrist':
                camera['label'] = prefix+'腕相机' if prefix else '腕部相机'
            elif facts.get('mount') == 'head':
                camera['label'] = '正前方'
            if facts.get('mount') in ('external','wrist','head'):
                camera['display_label'] = camera['label']
        for channel in cap.channels:
            if channel.transport != "whep":
                continue
            base = connection.get("media_stream_base") or f"http://{host}:{channel.port}/"
            camera["whep_url"] = urljoin(base.rstrip("/") + "/", channel.endpoint)
            break
        cameras.append(camera)
    attach_rgb_streams(connection, description, cameras, timeout)
    return cameras


def fetch_description(connection, timeout=3):
    """One Describe call yielding (legacy projection, raw v3 message).

    The robot client keeps the unprojected gRPC response on its State object;
    reading it here adds no RPC and no second cache.  Legacy v2 (or a test
    double without the accessor) returns ``None`` for the native half.
    """
    with grpc.insecure_channel(connection["motion_addr"]) as channel:
        transport = RapTransport(channel, address=connection["motion_addr"])
        description = transport.describe(timeout)
        state = getattr(transport, "_describe_state", None)
        accessor = getattr(state, "RawDescription", None)
        native = accessor() if callable(accessor) else None
    if description.protocol_version not in ("2", "3"):
        raise ValueError(f"unsupported RAP protocol: {description.protocol_version}")
    caps = {capability_key(c): c for c in description.capabilities}
    if len(caps) != len(description.capabilities):
        raise ValueError("duplicate RAP capability instance")
    if not description.runtime_id or any(not c.instance_id or not c.capability or "." in c.capability
                                         for c in description.capabilities):
        raise ValueError("missing RAP runtime or capability identity")
    return description, native


def read_description(connection, timeout=3, native_out=None):
    """Legacy API: return only the projected description.

    ``native_out`` is an optional one-slot list filled with the raw message
    from the same Describe call.  Existing callers/tests keep the old shape.
    """
    description, native = fetch_description(connection, timeout)
    if native_out is not None:
        native_out.append(native)
    return description


def _native_view(description, native):
    """Complete raw v3 tree, preserving every public field and future metadata."""
    source = native if native is not None else description
    return MessageToDict(source, preserving_proto_field_name=True)


def _declared_home_available(caps) -> bool:
    """Whether every declared motion instance also declares native return_home.

    Availability is a Describe fact, never inferred from a model name or an
    endpoint.  A runtime that homes only one arm must not light the two-arm
    button; the runtime-side serial dispatcher also targets only declared rows.
    """
    home, motion = set(), set()
    for cap in caps or ():
        if not isinstance(cap, dict):
            continue
        definition = cap.get("definition") or {}
        if definition.get("kind") != "action":
            continue
        instance = str(cap.get("instance_id") or "")
        capability = str(cap.get("capability") or "")
        if capability == "return_home":
            home.add(instance)
        elif capability in {"move_eef", "move_joints", "follow_trajectory"}:
            motion.add(instance)
    if not home:
        return False
    return motion <= home if motion else True


def native_description(connection, description, native=None):
    """Raw public description for a non-Desktop Device/Capability tree.

    This is the lossless fallback: devices, capability definitions, schemas,
    semantics and units come straight from the same Describe response.  The
    optional ``native`` message is that response before the robot client's
    legacy capability projection; when absent the projected message is used
    for compatibility with v2 and existing test doubles.
    """
    view = _native_view(description, native)
    caps = view.get("capabilities") or []
    if not caps:
        raise ValueError("RAP description has no capability declarations")
    kinds = {cap.get("definition", {}).get("kind") for cap in caps}
    interfaces = []
    if "state" in kinds:
        interfaces.append("GetState")
    if "observation" in kinds:
        interfaces.append("GetObs")
    # Native v3 has no legacy camera table; project the declared RGB
    # observations onto the platform's canonical slots so the preview panel and
    # recordings get real stream descriptors instead of placeholder paths.
    camera_description = native if native is not None else description
    rgb_profiles = {cap.definition.profile for cap in camera_description.capabilities
                    if cap.definition.kind == "observation" and cap.capability == "rgb"}
    cameras = (normalize_cameras(connection, camera_description, profiles=rgb_profiles)
               if rgb_profiles and connection.get('motion_addr') else [])
    # A native v3 dual-arm runtime that declares trajectory following and the
    # three canonical views exposes the same executable surface as the legacy
    # dual-arm EEF contract. Project that fact so the platform's VLA profile
    # matcher can use it; command transport still follows the declared RAP
    # version, not a legacy RPC.
    result = {"schema_version": 1, "id": connection["id"], "runtime_id": description.runtime_id,
            "label": connection.get("label", description.runtime_id), "kind": "input",
            "summary": "RAP native description", "rpc_service": "rap.v3.RAP" if description.protocol_version == "3" else "rap.v2.State",
            "interfaces": interfaces, "rap_capabilities": caps, "cameras": cameras,
            "capabilities": {"joint_zero_available": _declared_home_available(caps)},
            "rap_devices": view.get("devices") or [], "native_view": view}
    environment = {(cap.get("instance_id"), cap.get("capability")): cap for cap in caps
                   if cap.get("definition", {}).get("profile", "").startswith("rap://management/environment/")}
    reset_available = all(("environment", name) in environment for name in ("reset", "state"))
    result["capabilities"]["reset_available"] = reset_available
    if reset_available:
        interfaces.append("Reset")
        # Application wait budget for native environment initialization. The
        # registry's 10s default is suitable for small adapters, not scene loads.
        result['execution'] = {'reset_timeout_s': 300}
    if ("environment", "description") in environment and connection.get("motion_addr"):
        with grpc.insecure_channel(connection["motion_addr"]) as channel:
            env = RapTransport(channel, address=connection["motion_addr"]).env_read("Describe")
        tasks, current = env.get("tasks"), env.get("current_task")
        scenes = env.get("task_catalog")
        if tasks is not None or scenes is not None:
            if (not isinstance(tasks, list) or not tasks or len(tasks) > 100
                    or any(not isinstance(task, str) or not task for task in tasks)
                    or len(set(tasks)) != len(tasks) or current not in tasks):
                raise ValueError("invalid RAP environment task catalog")
            if scenes is None:
                scenes = [dict(id=task, label=task) for task in tasks]
            if (not isinstance(scenes, list) or len(scenes) > 100
                    or any(not isinstance(scene, dict) or not isinstance(scene.get("id"), str) for scene in scenes)
                    or len({scene['id'] for scene in scenes}) != len(scenes)
                    or {scene['id'] for scene in scenes if scene.get('available', True)} != set(tasks)):
                raise ValueError("RAP environment task availability does not match catalog")
            mode = env.get("scene_switch_mode")
            switchable = mode in ("restart", "hot") and reset_available
            result.update(env=env, scenes=scenes, selected_scene=current,
                          scene_seed_available=bool(env.get("seed_selection")) and switchable,
                          scene_switch_mode=mode if switchable else "fixed")
            if ("environment", "state") in environment:
                interfaces.append("Status")
            if switchable:
                interfaces.append("SelectScene")
    result["protocol_version"] = view.get("protocol_version", description.protocol_version)
    from cerebellum_robot.rap_arm_mapping import role_caps
    import system0_requirements
    trajectories = role_caps(result, 'slave').get(('action', 'follow_trajectory'), {})
    if ({'camera_front','camera_left','camera_right'} <= {c.get('id') for c in cameras}
            and all(trajectories.get(side) for side in ('left','right'))
            and system0_requirements.match(result, 'slave')['ok']):
        # A single arm, an unknown unit, or three copies of the front camera
        # do not constitute the legacy bimanual model's 14-dimensional ABI.
        result["motion_contract"] = "rap://motion/dual-arm-ee-trajectory/v1"
    else:
        from cerebellum_robot.motion_bridge import serial_pose_adapter,SERIAL_POSE_CONTRACT
        serial=serial_pose_adapter(result)
        stop=any(c.get('instance_id')=='robot' and c.get('capability')=='stop'
                 and c.get('definition',{}).get('access')=='write' for c in caps)
        if serial and stop and system0_requirements.match(result,'slave')['ok']:
            result.update(kind='simulation' if result.get('env') else 'dual_arm',motion_contract=SERIAL_POSE_CONTRACT,
                action={'layout':'left_xyz_rpy_gripper,right_xyz_rpy_gripper','dimensions':14,'space':'end_effector_pose',
                        'gripper_unit':'normalized_0_1','gripper_range':[0,1]},
                state={'position_unit':'m','pose_format':'xyz_xyzw','gripper_unit':'normalized_0_1','gripper_range':[0,1]},
                execution={**result.get('execution',{}),'action_chunk_alignment':False,'max_action_interpolation':1},
                execution_adapter={k:v for k,v in serial.items() if k!='targets'})
            interfaces.extend(name for name in ('Health','StreamState','ExecuteActionChunk','SafeStop') if name not in interfaces)
            if result.get('scene_switch_mode')=='fixed':
                result['scenes']=[scene for scene in result.get('scenes',[]) if scene['id']==result.get('selected_scene')]
    import joint_home
    if joint_home.rows(result):
        result['capabilities']['joint_zero_available'] = True
        result['platform_home'] = 'measured_joint_reference'
    return result


def _desktop_contract_present(description):
    """Only declarations using the Desktop execution contract may be projected."""
    profiles = set(STATE_PROFILES)
    profiles.update(action_profiles(("arm-ee-trajectory",)))
    desktop_instances = set(ALL_ARMS) | set(SLAVE_ARMS)
    return any(cap.definition.profile in profiles and cap.instance_id in desktop_instances
               for cap in description.capabilities)


def _map_description(connection, description, timeout=3, native=None):
    """Map a Describe result without rescuing malformed Desktop contracts."""
    # An explicitly read-only v3 server intentionally omits every motion
    # capability. Preserve its native state/camera surface instead of requiring
    # the Desktop executor ABI. Only the original wire access declarations can
    # establish this; a partial/missing write contract must still fail below.
    if (native is not None and native.protocol_version == '3'
            and native.capabilities
            and all(cap.definition.access == 'read' for cap in native.capabilities)):
        return native_description(connection, description, native=native)
    if any(c.definition.profile == "rap://x2real/move_eef/v1" for c in description.capabilities):
        return x2real_descriptor(connection, description, timeout)
    if any(c.definition.profile == "rap://robodojo/move-eef/v2" for c in description.capabilities):
        return robodojo_descriptor(connection, description, timeout)
    if _desktop_contract_present(description):
        return execution_descriptor(connection, description)
    if _joint_arm_ids(description):
        try:
            return joint7_descriptor(connection, description, timeout)
        except (ValueError, KeyError, TypeError):
            pass
    return native_description(connection, description, native=native)


def describe_input(connection, timeout=3):
    native = []
    description = read_description(connection, timeout, native_out=native)
    native = native[0] if native else None
    descriptor = _map_description(connection, description, timeout, native=native)
    descriptor.setdefault("native_view", _native_view(description, native))
    return descriptor


def describe(connection, timeout=3):
    native = []
    description = read_description(connection, timeout, native_out=native)
    native = native[0] if native else None
    descriptor = _map_description(connection, description, timeout, native=native)
    descriptor.setdefault("native_view", _native_view(description, native))
    return descriptor


def supports_vla(descriptor, option):
    """Boolean projection of the explainable negotiation shared with the UI."""
    from data_sources.vla_negotiation import evaluate
    return evaluate(descriptor, option)['compatible']


def _joint_arm_ids(description):
    """Collection 关节机型：按 state/arm 能力发现左右臂实例，不依赖 ID 命名。"""
    arms = {}
    for cap in description.capabilities:
        if cap.definition.kind != "state" or cap.definition.profile != "rap://state/arm/v1":
            continue
        semantics = MessageToDict(cap.definition.semantics)
        side = semantics.get("side")
        if side in ("left", "right"):
            arms.setdefault(side, cap.instance_id)
    return arms


def joint7_descriptor(connection, description, timeout=3):
    """把 collection 风格的双臂关节 Runtime 写成平台可执行的 joint7 契约。

    只按能力事实判断：左右臂各有 state/arm 与 move_joints、没有 EEF 轨迹。
    """
    caps = {capability_key(c): c for c in description.capabilities}
    arms = _joint_arm_ids(description)
    if set(arms) != {"left", "right"}:
        raise ValueError("joint7 robot requires left/right state/arm")
    for side, instance in arms.items():
        move = caps.get(f"{instance}.move_joints")
        if move is None or move.definition.kind != "action" or move.definition.profile != "rap://motion/joint-position/v1":
            raise ValueError(f"joint7 robot requires {instance}.move_joints")
    has_eef = all(caps.get(f"{arms[side]}.move_eef") for side in ("left", "right"))
    # 前相机必需；腕部若只有 vendor stream，则按 WHEP 预览声明，不伪造图像读取能力。
    cameras = []
    front = caps.get("camera.front.rgb")
    if front is None or front.definition.kind != "observation":
        raise ValueError("joint7 robot requires camera.front.rgb")
    front_channel = next((item for item in front.channels if item.transport == "whep"), None)
    front_url = ""
    if front_channel is not None:
        host = urlsplit("//" + connection["motion_addr"]).hostname
        if ":" in host:
            host = f"[{host}]"
        front_url = f"http://{host}:{front_channel.port}/{str(front_channel.endpoint or '').lstrip('/')}"
    cameras.append({"id": "camera_front", "role": "head", "label": front.definition.summary or "front",
                    "stream_path": "front", **({"whep_url": front_url} if front_url else {})})
    for side in ("left", "right"):
        stream = caps.get(f"camera.{side}_wrist.rgb_stream")
        if stream is None:
            continue
        channel = next((item for item in stream.channels if item.transport == "whep"), None)
        if channel is None:
            continue
        host = urlsplit("//" + connection["motion_addr"]).hostname
        if ":" in host:
            host = f"[{host}]"
        endpoint = str(channel.endpoint or "").lstrip("/")
        cameras.append({"id": f"camera_{side}", "role": f"{side}_wrist",
                        "label": stream.definition.summary or f"{side} wrist",
                        "whep_url": f"http://{host}:{channel.port}/{endpoint}"})
    if len({c["id"] for c in cameras}) < 2:
        raise ValueError("joint7 robot requires video streams for wrist cameras")
    result = MessageToDict(description, preserving_proto_field_name=True)
    caps_raw = result.get("capabilities", [])
    contract = "cerebellum.motion.v1/dual-arm-eef-pose" if has_eef else "cerebellum.motion.v1/dual-arm-joint7"
    return {
        "schema_version": 1, "id": connection["id"], "runtime_id": description.runtime_id,
        "label": connection.get("label", description.runtime_id), "kind": "humanoid",
        "summary": "RAP EEF Pose / State" if has_eef else "RAP Joint7 Motion / State",
        "rpc_service": "rap.v2.Motion", "motion_contract": contract,
        "rap_devices": result.get("devices", []), "rap_capabilities": caps_raw,
        "interfaces": ["Health", "GetState", "GetObs", "StreamState", "ExecuteActionChunk", "SafeStop"],
        "capabilities": {"teleop_available": False,
                         "joint_zero_available": all(caps.get(f"{arm}.move_joints") for arm in arms.values()),
                         "master_follow_available": False, "reset_before_run": False},
        "actuators": ["left_arm", "right_arm"],
        "execution": {"max_action_interpolation": 0, "action_chunk_alignment": False},
        "action": ({"dimensions": 14, "space": "end_effector_pose",
                    "layout": "left_xyz_xyzw_gripper,right_xyz_xyzw_gripper",
                    "angle_unit": "rad", "gripper_unit": "rad", "gripper_range": [0, 1],
                    "nullable_values": False, "max_steps": 256}
                   if has_eef else
                   {"dimensions": 14, "space": "joint_position",
                    "layout": "left_joint7,right_joint7", "angle_unit": "rad",
                    "gripper_unit": "normalized", "gripper_range": [0, 1],
                    "nullable_values": False, "max_steps": 256}),
        "state": ({"position_unit": "m", "pose_format": "xyz_xyzw",
                   "gripper_unit": "rad", "gripper_range": [0, 1],
                   "joint_layout": "left_joint7,right_joint7", "joint_count": 14}
                  if has_eef else
                  {"position_unit": "m", "pose_format": "xyz_xyzw",
                   "gripper_unit": "normalized", "gripper_range": [0, 1],
                   "joint_layout": "left_joint7,right_joint7", "joint_count": 14}),
        "cameras": cameras, "vla_available": False,
        "media": {"protocol": "whep"}, "inputs": {"available": False},
        "joint_targets": {side: instance for side, instance in arms.items()},
    }


def execution_descriptor(connection, description):
    if any(c.definition.profile == "rap://x2real/move_eef/v1" for c in description.capabilities):
        return x2real_descriptor(connection, description)
    caps = {capability_key(c): c for c in description.capabilities}
    def operation(name, profile, devices, required=False):
        entries = [caps.get(f"{device}.{name}") for device in devices]
        if not any(entries) and not required:
            return []
        for cap in entries:
            profiles = profile if isinstance(profile, (list, tuple)) else (profile,)
            if cap is None or cap.definition.kind != "action" or cap.definition.profile not in action_profiles(profiles):
                raise ValueError(f"unsupported RAP capability: {name}")
            semantics = MessageToDict(cap.definition.semantics)
            groups = semantics.get("target_groups") or (
                [semantics["arms"]] if semantics.get("arms") else
                [semantics.get("required_instances", [])])
            if set(devices) not in [set(group) for group in groups]:
                raise ValueError(f"unsupported RAP target group: {name}")
        # Native limits and source files belong to each arm, not the shared wire layout.
        if any(cap.definition.input != entries[0].definition.input
               or {k:v for k,v in MessageToDict(cap.definition.semantics).items() if k not in ("side", "arm_role", "native_pose_contract")}
               != {k:v for k,v in MessageToDict(entries[0].definition.semantics).items() if k not in ("side", "arm_role", "native_pose_contract")}
               for cap in entries[1:]):
            raise ValueError(f"RAP targets have different execution contracts: {name}")
        return entries

    motion_caps = operation("follow_trajectory", "arm-ee-trajectory", SLAVE_ARMS, required=True)
    states = [caps.get(f"{arm}.state") for arm in SLAVE_ARMS]
    if any(cap is None or cap.definition.kind != "state"
           or cap.definition.profile not in STATE_PROFILES for cap in states):
        raise ValueError("both slave arms must expose the RAP arm state contract")
    if ({k:v for k,v in MessageToDict(states[0].definition.semantics).items() if k not in ("side", "arm_role")}
            != {k:v for k,v in MessageToDict(states[1].definition.semantics).items() if k not in ("side", "arm_role")}):
        raise ValueError("arm state targets have different semantics")
    motion = motion_caps[0].definition
    semantics = MessageToDict(motion.semantics)
    state = MessageToDict(states[0].definition.semantics)
    if (semantics.get("layout") != "xyz_rpy_gripper"
            or semantics.get("gripper_unit") != "rad" or state.get("pose_format") != "xyz_xyzw"
            or state.get("gripper_unit") != "rad"
            or any(data.get("position_unit") != "m" or data.get("angle_unit") != "rad"
                   for data in (semantics, state))
            or not semantics.get("reference_frame")
            or semantics["reference_frame"] != state.get("reference_frame")):
        raise ValueError("RAP state/action units or layout are unsupported")
    schema = MessageToDict(motion.input)["properties"]
    cameras = normalize_cameras(connection, description,
                                profiles={"rap://vision/rgb-image/v1", RGB_PROFILE})
    interfaces = ["Health", "GetState", "GetObs", "StreamState", "ExecuteActionChunk", "SafeStop"]
    for name, method, profile, devices in (
            ("return_home", "ReturnHome", ("arm-home", "desktop-four-arm-home"), ALL_ARMS),
            ("set_gripper_position", "SetGrippers", "arm-gripper-position", SLAVE_ARMS),
            ("calibrate_gripper_zero", "CalibrateGripperZero", "arm-gripper-zero", SLAVE_ARMS)):
        if operation(name, profile, devices):
            interfaces.append(method)
    if semantics.get("pausable"):
        interfaces.append("SetActionPaused")
    return {"schema_version": 1, "id": connection["id"], "runtime_id": description.runtime_id,
        "label": connection.get("label", description.runtime_id), "kind": "dual_arm",
        "summary": "Desktop · RAP V3" if description.protocol_version == "3" else "RAP Motion / State",
        "rpc_service": "rap.v3.RAP" if description.protocol_version == "3" else "rap.v2.Motion",
        "motion_contract": "rap://motion/dual-arm-ee-trajectory/v1",
        "rap_devices": MessageToDict(description, preserving_proto_field_name=True).get("devices", []),
        "interfaces": interfaces, "rap_capabilities": MessageToDict(description, preserving_proto_field_name=True)["capabilities"],
        "capabilities": {"joint_zero_available": "ReturnHome" in interfaces,
                         "teleop_available": bool(semantics.get("target_groups")),
                         "master_follow_available": bool(semantics.get("target_groups"))},
        "actuators": ["left_arm", "right_arm", "left_gripper", "right_gripper"],
        "execution": {"max_action_interpolation": int(schema["interpolation"]["maximum"]),
                      "action_chunk_pause_resume": bool(semantics.get("pausable")),
                      "action_chunk_alignment": False},
        "action": {"dimensions": 14, "space": "end_effector_pose", "layout": "left_xyz_rpy_gripper,right_xyz_rpy_gripper",
                   "angle_unit": "rad", "gripper_unit": "rad", "gripper_range": semantics["gripper_range"],
                   "nullable_values": True, "max_steps": int(schema["steps"]["maxItems"])},
        "state": {"position_unit": "m", "pose_format": "xyz_xyzw", "gripper_unit": "rad",
                  "gripper_range": state.get("gripper_range", semantics["gripper_range"])},
        "cameras": cameras,
        "media": {"protocol": "whep" if any(c.get("whep_url") for c in cameras) else "none"},
        "inputs": {"available": False}}


def x2real_descriptor(connection, description, timeout=3):
    """Register the official X2Real backend in the existing Harness task flow.

    This contract supports direct RAP actions, not the platform's VLA action
    chunk format. Keep discovery explicit instead of impersonating RoboDojo.
    """
    caps = {capability_key(c): c for c in description.capabilities}
    arms = [c.instance_id for c in description.capabilities
            if c.capability == 'move_eef' and c.definition.profile == 'rap://x2real/move_eef/v1']
    if not arms or len(set(arms)) != len(arms):
        raise ValueError('incomplete X2Real RAP contract')
    for side in arms:
        for name, kind, profile in (("move_eef", "action", "rap://x2real/move_eef/v1"),
                                    ("state", "state", "rap://state/arm/v1")):
            cap = caps.get(f"{side}.{name}")
            if (cap is None or cap.definition.kind != kind
                    or cap.definition.profile != profile):
                raise ValueError("incomplete X2Real RAP contract")
            semantics = MessageToDict(cap.definition.semantics)
            expected = dict(reference_frame="environment_world", pose_format="xyz_xyzw",
                            position_unit="m", gripper_unit="normalized_0_1")
            if any(semantics.get(k) != v for k, v in expected.items()):
                raise ValueError("unsupported X2Real units/frame")
    cameras = normalize_cameras(connection, description,
                                 profiles={"rap://x2real/rgb/v1"}, timeout=timeout)
    with grpc.insecure_channel(connection["motion_addr"]) as channel:
        env = RapTransport(channel, address=connection["motion_addr"]).env_read("Describe", timeout)
    for camera, instance in zip(cameras, ('camera.front', 'camera.left_wrist', 'camera.right_wrist')):
        camera['role'] = env.get('camera_roles', {}).get(instance, camera['role'])
        camera['label'] = env.get('cameras', {}).get(instance, camera['label'])
    tasks = env.get("tasks")
    if (not isinstance(tasks, list) or not 1 <= len(tasks) <= 100
            or any(not isinstance(task, str) or not task for task in tasks)
            or len(set(tasks)) != len(tasks) or env.get("current_task") not in tasks):
        raise ValueError("invalid X2Real task catalog")
    scenes = env.get("task_catalog", [dict(id=task, label=task) for task in tasks])
    if (not isinstance(scenes, list) or len(scenes) > 100
            or any(not isinstance(scene, dict) or not isinstance(scene.get("id"), str) for scene in scenes)
            or len({scene['id'] for scene in scenes}) != len(scenes)
            or {scene['id'] for scene in scenes if scene.get('available', True)} != set(tasks)):
        raise ValueError("X2Real task availability does not match catalog")
    switchable = env.get("scene_switch_mode") == "restart"
    raw = MessageToDict(description, preserving_proto_field_name=True)
    return dict(schema_version=1, id=connection["id"], runtime_id=description.runtime_id,
        label=connection.get("label", description.runtime_id), kind="simulation",
        summary="X2Real · 官方机型控制器 / RGB / 环境判定",
        rpc_service="rap.v3.RAP" if description.protocol_version == "3" else "rap.v2.Motion",
        motion_contract="rap://x2real/move_eef/v1", vla_available=False,
        action=dict(space="rap_targets", layout="rap_targets", pose_format="xyz_xyzw",
                    position_unit="m", reference_frame="environment_world",
                    tool_reference=MessageToDict(caps[arms[0]+'.move_eef'].definition.semantics).get('tool_reference'),
                    gripper_unit="normalized_0_1", gripper_range=[0, 1]),
        state=dict(pose_format="xyz_xyzw", position_unit="m", reference_frame="environment_world",
                   end_pose_reference="official controller point", gripper_unit="normalized_0_1",
                   gripper_range=[0, 1], arm_sides=arms),
        interfaces=["Health", "GetState", "GetObs", "StreamState", "ExecuteAction",
                    "SafeStop", "Reset", "Status"] + (["SelectScene"] if switchable else []),
        rap_capabilities=raw["capabilities"], rap_devices=raw.get("devices", []), env=env,
        capabilities=dict(joint_zero_available=_declared_home_available(raw["capabilities"]),
                          teleop_available=False,
                          master_follow_available=False, reset_before_run=True),
        cameras=cameras, media=dict(protocol="mjpeg" if any(c.get("mjpeg_url") for c in cameras) else "none"),
        execution=dict(reset_timeout_s=660), scenes=scenes,
        scene_seed_available=bool(env.get("seed_selection")),
        scene_switch_mode="restart" if switchable else "fixed", selected_scene=env['current_task'])


def robodojo_descriptor(connection, description, timeout=3):
    caps = {capability_key(c): c for c in description.capabilities}
    for side in ("left", "right"):
        for capability, profile, kind in (("move_eef", "move-eef", "action"), ("state", "arm-state", "state")):
            cap = caps.get(f"{side}.{capability}")
            if cap is None or cap.definition.profile != f"rap://robodojo/{profile}/v2" or cap.definition.kind != kind:
                raise ValueError("incomplete RoboDojo RAP contract")
            semantics = MessageToDict(cap.definition.semantics)
            if any(semantics.get(k) != v for k, v in dict(pose_format="xyz_xyzw", position_unit="m",
                    reference_frame="environment_world", gripper_unit="normalized_0_1").items()):
                raise ValueError("unsupported RoboDojo units/frame")
    grippers = all(any(c.instance_id == f"{side}.gripper" and c.capability == "set_gripper_position"
                      and c.definition.profile == "rap://robodojo/set-gripper/v2"
                      and c.definition.kind == "action" for c in description.capabilities)
                   for side in ("left", "right"))
    cameras = []
    for name, instance, role in (("front", "front", "head"), ("left", "left_wrist", "left_wrist"),
                                  ("right", "right_wrist", "right_wrist")):
        cap = caps.get(f"camera.{instance}.rgb")
        if cap is None or cap.definition.profile != "rap://robodojo/rgb-image/v2" or cap.definition.kind != "observation":
            raise ValueError("missing RoboDojo RGB camera")
        camera = dict(id=f"camera_{name}", role=role, label=instance)
        stream_cap = caps.get(f"camera.{instance}.rgb_stream")
        if stream_cap is not None:
            channel = next((item for item in stream_cap.channels if item.transport == "whep"), None)
            if channel is not None and channel.endpoint:
                host = urlsplit("//" + connection["motion_addr"]).hostname
                if host:
                    camera["whep_url"] = f"http://{host}:{channel.port}{channel.endpoint}"
        cameras.append(camera)
    attach_rgb_streams(connection, description, cameras, timeout)
    with grpc.insecure_channel(connection["motion_addr"]) as channel:
        env = RapTransport(channel, address=connection["motion_addr"]).env_read("Describe", timeout)
    tasks = env.get("tasks", [])
    if (not isinstance(tasks, list) or not 1 <= len(tasks) <= 100
            or any(not isinstance(task, str) or not task for task in tasks)
            or len(set(tasks)) != len(tasks) or env.get("current_task") not in tasks):
        raise ValueError("invalid Env task catalog")
    joint14 = True
    for side in ("left", "right"):
        joint = caps.get(f"{side}.move_joints")
        state = MessageToDict(caps[f"{side}.state"].definition.semantics)
        semantics = MessageToDict(joint.definition.semantics) if joint else {}
        schema = MessageToDict(joint.definition.input) if joint else {}
        positions = schema.get("properties", {}).get("joint_positions", {})
        joint14 &= bool(joint and joint.definition.profile == "rap://robodojo/move-joints/v2"
            and semantics.get("joint_unit") == "rad"
            and semantics.get("joint_order") == "same as state.joints_pos"
            and semantics.get("control_dt_s") == .04
            and positions.get("minItems") == positions.get("maxItems") == 6
            and state.get("vla_gripper_field") == "gripper_native")
    return dict(schema_version=1, id=connection["id"], runtime_id=description.runtime_id,
        label=connection.get("label", description.runtime_id), kind="simulation",
        summary="RAP Motion / State / Env · 原生动作；VLA 需要匹配动作契约",
        rpc_service=("rap.v3.RAP" if description.protocol_version == "3" else "rap.v2.Motion"), motion_contract="rap://robodojo/move-eef/v2",
        interfaces=["Health", "GetState", "GetObs", "StreamState", "ExecuteAction", "SafeStop", "Reset", "Status", "SelectScene"]
            + (["ExecuteActionChunk"] if False else []) + (["SetGrippers"] if grippers else []),
        rap_capabilities=MessageToDict(description, preserving_proto_field_name=True)["capabilities"],
        rap_devices=MessageToDict(description, preserving_proto_field_name=True).get("devices", []),
        env=env, capabilities={"joint_zero_available": True, "teleop_available": False,
                               "master_follow_available": False, "reset_before_run": True},
        cameras=cameras, media=dict(protocol="whep" if any(c.get("whep_url") for c in cameras) else "none"),
        execution=dict(reset_timeout_s=300), scenes=[dict(id=task, label=task) for task in tasks],
        scene_switch_mode="hot", selected_scene=env["current_task"])
