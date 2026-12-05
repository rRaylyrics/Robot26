"""Versioned public capabilities of a remote System0.

Uses main's capability vocabulary without importing a local machine profile or
claiming its ROS rates / physical gripper range for a remote adapter. The wire
motion contract and Describe interfaces remain authoritative. No hardware I/O.
"""
from __future__ import annotations

import copy

SCHEMA_VERSION = 1
MOTION_SERVICE = "rap.v2.Motion"
ADAPTER_SERVICE = "cerebellum.system0.v1.Adapter"
DEXTEROUS_HAND_CONTRACTS = {
    "cerebellum.motion.v1/shadow-hand-joint20",
    "cerebellum.motion.v1/wuji-hand-v1-joint20",
}


def capability_manifest(descriptor: dict) -> dict:
    """Project a validated Describe v1 into the common RPC capability schema.

    This is an RPC profile of the capability vocabulary, not a declaration that
    every Desktop ROS channel (or its minimum sampling rate) exists remotely.
    Legacy descriptors are normalized at the Client boundary; new adapters send
    this as ``capability_manifest`` in Describe using the same function.
    """
    methods = set(descriptor.get("interfaces") or [])
    flags = descriptor.get("capabilities") or {}
    entries = []

    def add(key, label, reads=(), actions=(), events=(), *, service=MOTION_SERVICE,
            channels=(), contract=None, enabled=True):
        needed = set(reads) | set(actions)
        if not enabled or (service == MOTION_SERVICE and not needed <= methods):
            return
        entries.append({
            "id": key, "version": 1, "label": label,
            "rpc_service": service,
            "provides": list(reads), "actions": list(actions),
            "events": list(events), "channels": list(channels),
            "contract": copy.deepcopy(contract or {}),
        })

    action = copy.deepcopy(descriptor.get("action") or {})
    state = copy.deepcopy(descriptor.get("state") or {})
    motion_contract = descriptor.get("motion_contract")
    hand_contract = motion_contract in DEXTEROUS_HAND_CONTRACTS
    add("hand.motion" if hand_contract else "arm.motion",
        "灵巧手运动" if hand_contract else "双臂运动",
        ("GetState",), ("ExecuteActionChunk", "SafeStop"),
        channels=(("hand.right.pose", "hand.right.joints") if hand_contract else
                  ("arm.left.pose", "arm.right.pose", "arm.left.joints", "arm.right.joints")),
        contract={"motion_contract": motion_contract, "state": state, "action": action,
                  "execution": descriptor.get("execution") or {}})
    add("arm.motion.pause", "动作块暂停与继续", actions=("SetActionPaused",),
        enabled=bool((descriptor.get("execution") or {}).get("action_chunk_pause_resume")),
        contract={"scope": "chunk_request", "resume": "next_unsent_interpolated_step"})
    add("gripper.motion", "夹爪控制", ("GetState",), ("ExecuteActionChunk",),
        channels=("gripper.left.opening", "gripper.right.opening"),
        contract={"range": action.get("gripper_range", [0, 1]),
                  "unit": action.get("gripper_unit", "normalized"),
                  "via_action_chunk": True}, enabled=not hand_contract)
    cameras = descriptor.get("cameras") or []
    for cap, label, roles in (("video.front", "前视相机", {"head"}),
                              ("video.wrist", "腕部相机", {"left_wrist", "right_wrist"})):
        views = [c for c in cameras if c.get("role") in roles]
        add(cap, label, ("GetObs",), enabled=roles <= {c.get("role") for c in views},
            contract={"cameras": views, "media": descriptor.get("media") or {}})
    add("teleop.master_arm", "人工遥操", reads=("GetState",), actions=("ExecuteActionChunk",),
        enabled=bool(flags.get("teleop_available")),
        contract={"master_follow": bool(flags.get("master_follow_available"))})
    add("record.bag", "数据包录制", ("GetRecordStatus",), ("StartRecord", "StopRecord"),
        enabled=bool(flags.get("vendor_recording_available")))
    add("record.device", "设备数据录制与导出", ("GetRecordStatus", "GetRecordArtifacts", "DownloadRecordArtifact"),
        ("StartRecord", "StopRecord"), enabled=bool(flags.get("recording_export_available")),
        contract=descriptor.get("recording") or {})
    add("record.replay", "回放采集", ("GetReplayStatus",), ("StartReplay", "StopReplay"),
        enabled=bool(flags.get("recording_available")))
    add("simulation.reset", "仿真重置", actions=("Reset",),
        enabled=descriptor.get("kind") == "simulation" and bool(flags.get("reset_before_run")),
        contract={"timeout_s": (descriptor.get("execution") or {}).get("reset_timeout_s", 10)})
    add("input.joystick", "操作员输入", events=("StreamInputs",), service=ADAPTER_SERVICE,
        enabled=bool((descriptor.get("inputs") or {}).get("available")),
        contract={"schema_version": (descriptor.get("inputs") or {}).get("schema_version", 1)})
    return {"schema_version": SCHEMA_VERSION, "profile": "system0-rpc",
            "id": descriptor.get("id"),
            "motion_contract": descriptor.get("motion_contract"),
            "capabilities": sorted(entries, key=lambda item: item["id"])}


def validate_capability_manifest(descriptor: dict) -> dict:
    """Reject contradictory/version-unknown declarations before activation."""
    expected = capability_manifest(descriptor)
    declared = descriptor.get("capability_manifest")
    if declared is None:
        return expected
    if not isinstance(declared, dict):
        raise ValueError("capability_manifest must be an object")
    if isinstance(declared.get("schema_version"), bool) or declared.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported capability manifest schema")
    if declared != expected:
        raise ValueError("capability manifest contradicts Adapter interfaces or motion contract")
    return copy.deepcopy(declared)


def machine_summary(descriptor: dict) -> dict:
    manifest = validate_capability_manifest(descriptor)
    return {"ok": True, "id": descriptor.get("id"),
            "label": descriptor.get("label") or descriptor.get("id"),
            "source": "adapter" if descriptor.get("capability_manifest") else "adapter-v1-compat",
            "schema_version": SCHEMA_VERSION, "profile": "system0-rpc",
            "motion_contract": descriptor.get("motion_contract"),
            "capabilities": manifest["capabilities"]}
