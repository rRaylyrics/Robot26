"""Master/slave device roles within connected RAP System0s."""
import system0_requirements
from cerebellum_robot.rap_arm_mapping import role_caps, gripper_caps

SIDES = ("master", "slave")


def readable_targets(descriptor):
    """Declared state/observation targets only; never infer from arm/frame names.

    Once any declaration carries an explicit access value, missing access is
    not readable: this matches the backend read gate, which switches to
    explicit ``access == "read"`` for partial-access descriptors.  Legacy
    all-missing descriptors keep the state/observation fallback.
    """
    caps = (descriptor or {}).get("rap_capabilities") or []
    explicit_access = any(
        isinstance((cap.get("definition") or {}).get("access"), str)
        and (cap.get("definition") or {}).get("access")
        for cap in caps)
    result = []
    for cap in caps:
        definition = cap.get("definition") or {}
        access = definition.get("access")
        if not isinstance(access, str) or not access:
            access = "" if explicit_access else (
                "read" if definition.get("kind") in {"state", "observation"} else "")
        if access != "read":
            continue
        instance_id = cap.get("instance_id")
        capability = cap.get("capability")
        if isinstance(instance_id, str) and isinstance(capability, str):
            result.append({"instance_id": instance_id, "capability": capability})
    return result


def execution_supported(profile):
    """Native capability facts, independent of the discovery transport kind."""
    if profile.get('kind') != 'input':
        return True
    try:
        descriptor = profile.get('descriptor') or {}
        return bool(system0_requirements.match(descriptor, 'slave')['ok']
                    or (native_arm_execution_match(descriptor) or {}).get('ok'))
    except (KeyError, TypeError, ValueError):
        return False


def native_arm_execution_match(descriptor):
    """Single/native arm admission without claiming the bimanual model ABI.

    Reuse the existing native RAP-target requirement path. This application
    view does not alter the stored descriptor, hardware roles or wire contract.
    Ambiguous arm selection still needs an explicit application binding.
    """
    if descriptor.get('rpc_service') != 'rap.v3.RAP':
        return None
    states = role_caps(descriptor, 'slave').get(('state', 'state'), {})
    sides = tuple(side for side in ('left','right') if states.get(side))
    if not sides:
        return None
    devices = {d.get('instance_id'):d for d in descriptor.get('rap_devices') or []}
    declared = [cap for cap in descriptor.get('rap_capabilities') or []
                if cap.get('capability') == 'state'
                and (cap.get('definition') or {}).get('kind') == 'state'
                and devices.get(cap.get('instance_id'), {}).get('type') == 'arm']
    if declared and len(declared) != len(sides):
        return None
    view = {**descriptor,
            'action': {**(descriptor.get('action') or {}), 'space':'rap_targets'},
            'state': {**(descriptor.get('state') or {}), 'arm_sides':sides},
            'capabilities': {**(descriptor.get('capabilities') or {}), 'teleop_available':False}}
    report = system0_requirements.match(view, 'slave')
    return {**report, 'mode':'native_arm'}


def merge_selection(record, profiles=None, **patches):
    result = {}
    for side in SIDES:
        current = record.get(side) or {}
        selected = current.get("system0", record.get("system0") if side == "slave" else None)
        patch = patches.get(side)
        if patch is not None:
            if not isinstance(patch, dict) or set(patch) != {"system0"}:
                raise ValueError(f"{side} 需为对象 {{system0}}")
            selected = patch["system0"]
            if selected is not None:
                if not isinstance(selected, str) or selected not in (profiles or {}):
                    raise ValueError(f"unknown RAP System0: {selected}")
                option = device_option(profiles[selected], side)
                if not option["available"]:
                    missing = "、".join(option["match"]["missing"]) or "能力不满足"
                    raise ValueError(f"{selected} 不满足 {side} 侧需求：{missing}")
        result[side] = {"system0": selected}
    return result


def execution_id(record, legacy_id=''):
    """Resolve execution once; explicit slave=None never falls back to legacy."""
    return merge_selection({'system0': legacy_id, **(record or {})})['slave']['system0'] or ''


def device_option(profile, side):
    descriptor = profile.get("descriptor") or {}
    report = system0_requirements.match(descriptor, side)
    if side == 'slave' and not report['ok']:
        native = native_arm_execution_match(descriptor)
        if native and native['ok']:
            report = native
    caps = [cap for group in role_caps(descriptor, side).values() for cap in group.values() if cap]
    connection = profile.get("connection") or {}
    return {"id": profile["id"], "label": profile["label"],
            "address": connection.get("motion_addr", ""),
            "available": bool(report["ok"] and connection.get("configured")
                             and not profile.get("discovery_error")),
            "match": report,
            "capabilities": [f"{cap['instance_id']}.{cap['capability']}" for cap in caps]}


def payload(record, profiles):
    result = {}
    for side, selection in merge_selection(record).items():
        # 下拉列出全部已配置连接（不满足的禁用并显示缺失清单），
        # 匹配失败的机器不能被 merge_selection 保存。
        options = [device_option(profile, side) for profile in profiles.values()
                   if (profile.get("connection") or {}).get("configured")]
        selected = next((option for option in options if option["id"] == selection["system0"]), None)
        result[side] = {**selection, "options": options, "selected_profile": selected}
    return result


def machines_payload(profiles, connections, errors=None, *, include_capabilities=True):
    """The registered-RAP machine list (legacy simulators excluded).

    ``include_capabilities=False`` 时省掉每台机的 rap_capabilities 原样清单
    （实测 21 项能力 ≈ 17KB/台）：清单轮询只要在线/角色/能力数，详情弹窗
    单独取 `GET /system0/machines/<id>` 拿全量。
    """
    errors = errors or {}
    machines = []
    for machine_id, connection in (connections or {}).items():
        profile = profiles.get(machine_id) or {}
        descriptor = profile.get("descriptor") or {}
        caps = descriptor.get("rap_capabilities") or []
        native_view = descriptor.get("native_view") or {}
        native_caps = native_view.get("capabilities") or []
        native_count = len(native_caps) if native_caps else None
        high = descriptor.get("capabilities")
        joint_zero_available = bool(high.get("joint_zero_available")) if isinstance(high, dict) else False
        try:
            master_ok = system0_requirements.match(descriptor, "master")["ok"]
            legacy_slave_ok = system0_requirements.match(descriptor, "slave")["ok"]
            native = native_arm_execution_match(descriptor)
            slave_ok = legacy_slave_ok or bool(native and native['ok'])
        except Exception:  # noqa: BLE001 - unknown native models stay listable
            master_ok = slave_ok = legacy_slave_ok = False
        machine = {
            "id": machine_id,
            "label": profile.get("label") or machine_id,
            "address": connection.get("motion_addr", ""),
            "runtime_id": descriptor.get("runtime_id", ""),
            "protocol_version": str(native_view.get('protocol_version')
                or descriptor.get('protocol_version')
                or ('3' if descriptor.get('rpc_service')=='rap.v3.RAP' else '')),
            "online": bool(machine_id not in errors and caps
                          and not profile.get("discovery_error")),
            "error": errors.get(machine_id) or profile.get("discovery_error"),
            "master_ok": master_ok,
            "input_modes": system0_requirements.input_modes(descriptor),
            "slave_ok": slave_ok,
            "master_follow_ok": system0_requirements.master_follow_supported(descriptor),
            # Inventory is a capability fact. The bimanual teleop bridge has
            # its own stricter gripper_supported contract and cannot decide
            # whether a single native gripper exists.
            "gripper": bool(gripper_caps(descriptor)),
            # 原生全量树优先；缺失 raw 来源时保留 legacy 计数并明确 source。
            "capabilities_count": native_count if native_count is not None else len(caps),
            "declaration_revision": profile.get("declaration_revision"),
            "native_capabilities_count": native_count,
            "legacy_capabilities_count": len(caps),
            "native_capabilities_source": "raw" if native_count is not None else "legacy",
            "joint_zero_available": joint_zero_available,
            "platform_home": descriptor.get('platform_home'),
            "native_only": bool(caps) and not (master_ok or legacy_slave_ok),
            "readable_targets": readable_targets(descriptor),
        }
        # 每台机自己的功能画像（作为主端/从端各自可用什么），独立于当前选择。
        try:
            from system0_features import report as _feature_report
            feature_descriptor = {**descriptor,
                                  "platform_features": dict(profile.get("platform_features") or {})}
            machine["features"] = _feature_report(feature_descriptor,
                                                  feature_descriptor)["features"]
        except Exception:
            machine["features"] = []
        if include_capabilities:
            # 详情弹窗展示「注册时 Adapter 声明了什么」：原样透传 Describe 的
            # 能力清单（action/state/observation 全量，不按可读性过滤，
            # 也不与上面的 capabilities_count 拆分口径）。
            machine["rap_capabilities"] = native_caps or caps
            machine["rap_devices"] = (descriptor.get("rap_devices")
                                      or native_view.get("devices") or [])
        machines.append(machine)
    return machines
