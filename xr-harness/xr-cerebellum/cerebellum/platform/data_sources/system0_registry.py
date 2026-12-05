"""Adapter-owned discovery; the platform registry contains connection data only.

Describe uses protobuf Empty -> Struct to be additive to existing motion stubs.
Only an explicitly configured UNIMPLEMENTED response permits legacy fallback.
Network, identity, schema and contract errors always fail closed.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
from pathlib import Path
from urllib.parse import urlparse

from cerebellum_robot.rap_transport import validate_read_targets

# Trusted declarative RAP providers (plugins/device_providers.py).  They only
# contribute connection data; Describe/validation and the host write gateway
# remain unchanged.  Tests/future central registry may inject a registry.
_DEVICE_PROVIDER_REGISTRY = None
_UNSET = object()

# Written into the existing system0.json when a trusted provider connection is
# explicitly activated.  It is a non-secret identity/endpoint fingerprint: on
# the next boot a missing/disabled provider, a same-id user row or a changed
# endpoint must fail closed instead of silently selecting another machine.
PROVIDER_SELECTION_SOURCE = "trusted-rap-provider"
PROVIDER_IDENTITY_FIELDS = (
    "id", "motion_addr", "media_stream_base",
    "role", "input_targets", "input_rate_hz",
)


def provider_connection_fingerprint(connection) -> str:
    """Stable, secret-free fingerprint of one validated RAP connection."""
    value = connection if isinstance(connection, dict) else {}
    identity = {}
    for field in PROVIDER_IDENTITY_FIELDS:
        item = value.get(field)
        if item in (None, "", [], {}):
            continue
        identity[field] = item
    encoded = json.dumps(
        identity, sort_keys=True, ensure_ascii=False, default=str)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


DESCRIBE_METHOD = "/cerebellum.system0.v1.Adapter/Describe"
CONTRACT = "rap://motion/dual-arm-ee-trajectory/v1"
JOINT14_CONTRACT = "cerebellum.motion.v1/dual-arm-joint14"
SHADOW20_CONTRACT = "cerebellum.motion.v1/shadow-hand-joint20"
WUJI20_CONTRACT = "cerebellum.motion.v1/wuji-hand-v1-joint20"
JOINT7_CONTRACT = "cerebellum.motion.v1/dual-arm-joint7"
EEF_POSE_CONTRACT = "cerebellum.motion.v1/dual-arm-eef-pose"
SERIAL_POSE_CONTRACT = "cerebellum.motion.v1/dual-arm-serial-eef"
DEXTEROUS_HAND_CONTRACTS = {SHADOW20_CONTRACT, WUJI20_CONTRACT}
CONTRACT_LAYOUTS = {
    CONTRACT: "left_xyz_rpy_gripper,right_xyz_rpy_gripper",
    JOINT14_CONTRACT: "left_joint6_gripper,right_joint6_gripper",
    SHADOW20_CONTRACT: "right_hand_joint20",
    WUJI20_CONTRACT: "right_hand_joint20",
    JOINT7_CONTRACT: "left_joint7,right_joint7",
    EEF_POSE_CONTRACT: "left_xyz_xyzw_gripper,right_xyz_xyzw_gripper",
    SERIAL_POSE_CONTRACT: "left_xyz_rpy_gripper,right_xyz_rpy_gripper",
}
MOTION_SERVICE = "rap.v2.Motion"
REQUIRED = {"Health", "GetState", "GetObs", "ExecuteActionChunk", "SafeStop"}
FLAGS = {
    "teleop_available": "ExecuteActionChunk", "joint_zero_available": "ReturnHome",
    "hand_eye_available": "StartHandEyeCalibration",
    "vendor_recording_available": "StartRecord", "reset_before_run": "Reset", "reset_available": "Reset",
    "recording_export_available": "GetRecordArtifacts",
    "master_follow_available": "ExecuteActionChunk",
}
CAPABILITY_METHODS = {
    **{name: {method} for name, method in FLAGS.items()},
    # ReturnHome is preferred, but adapters with native move_joints can be
    # zeroed by the platform (generic joint-zero fallback).
    "joint_zero_available": set(),
    "hand_eye_available": {"StartHandEyeCalibration", "HandEyeCalibrationStatus", "CancelHandEyeCalibration"},
    "vendor_recording_available": {"StartRecord", "StopRecord", "GetRecordStatus"},
    "recording_export_available": {"StartRecord", "StopRecord", "GetRecordStatus", "GetRecordArtifacts", "DownloadRecordArtifact"},
}


def validate_media_url(value):
    if not isinstance(value, str):
        raise ValueError("media URL must be a string")
    parsed = urlparse(value)
    if value and (parsed.scheme not in {"http", "https"} or not parsed.hostname
                  or parsed.username or parsed.password or parsed.fragment):
        raise ValueError("media URL must be an absolute HTTP(S) URL without credentials or fragment")
    return value


def _validate_gripper_contract(value, label):
    if (not isinstance(value, list) or len(value) != 2
            or any(isinstance(item, bool) or not isinstance(item, (int, float))
                   or not math.isfinite(float(item)) for item in value)
            or float(value[0]) >= float(value[1])):
        raise ValueError(f"{label} gripper range must contain two increasing finite numbers")


def validate_descriptor(value, expected_id):
    if not isinstance(value, dict) or isinstance(value.get("schema_version"), bool) or value.get("schema_version") != 1:
        raise ValueError("unsupported System0 descriptor schema")
    if value.get("id") != expected_id:
        raise ValueError("System0 descriptor identity mismatch")
    if value.get("kind") == "input":
        caps = value.get("rap_capabilities", [])
        if (value.get("rpc_service") not in ("rap.v2.State", "rap.v3.RAP") or not value.get("runtime_id")
                or not caps
                or any(not cap.get("instance_id") or not cap.get("capability") for cap in caps)
                or len({(cap["instance_id"], cap["capability"]) for cap in caps}) != len(caps)):
            raise ValueError("invalid RAP input description")
        return copy.deepcopy(value)
    motion_contract = value.get("motion_contract")
    if motion_contract in ("rap://robodojo/move-eef/v2", "rap://robodojo/move-joints/v2",
                           "rap://x2real/move_eef/v1"):
        # Native targets are validated by RAP itself; this profile grants no
        # platform trajectory/VLA conversion or Desktop teleoperation.
        if (value.get("kind") != "simulation" or value.get("rpc_service") not in (MOTION_SERVICE, "rap.v3.RAP")
                or not value.get("runtime_id") or not value.get("env")
                or (motion_contract in ("rap://robodojo/move-eef/v2", "rap://x2real/move_eef/v1")
                    and "ExecuteActionChunk" in value.get("interfaces", []))):
            raise ValueError("invalid native RAP simulation descriptor")
        return copy.deepcopy(value)
    if motion_contract not in CONTRACT_LAYOUTS:
        raise ValueError("unsupported motion contract; an explicit action adapter is required")
    if value.get("rpc_service", MOTION_SERVICE) not in (MOTION_SERVICE, "rap.v3.RAP"):
        raise ValueError("adapter does not expose the standard System0 motion service")
    if value.get("kind") not in ("simulation", "dual_arm", "humanoid", "mobile_base"):
        raise ValueError("invalid System0 kind")
    interfaces = value.get("interfaces")
    if not isinstance(interfaces, list) or not all(isinstance(x, str) for x in interfaces):
        raise ValueError("interfaces must be a list of method names")
    if not REQUIRED.issubset(interfaces):
        raise ValueError("adapter is missing required control/safety interfaces")
    caps = value.get("capabilities", {})
    if not isinstance(caps, dict):
        raise ValueError("capabilities must be an object")
    for key, method in FLAGS.items():
        if key in caps and not isinstance(caps[key], bool):
            raise ValueError(f"{key} must be boolean")
        missing = CAPABILITY_METHODS[key] - set(interfaces)
        if caps.get(key) and missing:
            raise ValueError(f"{key} requires {', '.join(sorted(missing))}")
    if (caps.get("reset_before_run") or caps.get("reset_available")) and value["kind"] != "simulation":
        raise ValueError("automatic Reset is only allowed for simulation")
    timing = value.get("execution", {})
    if not isinstance(timing, dict):
        raise ValueError("execution must be an object")
    interpolation = timing.get("max_action_interpolation", 0)
    if isinstance(interpolation, bool) or not isinstance(interpolation, (int, float)) or not float(interpolation).is_integer() or not 0 <= interpolation <= 20:
        raise ValueError("invalid interpolation limit")
    if not isinstance(timing.get("action_chunk_alignment", False), bool):
        raise ValueError("invalid action_chunk_alignment")
    reset_timeout = timing.get("reset_timeout_s", 10)
    if (isinstance(reset_timeout, bool)
            or not isinstance(reset_timeout, (int, float))
            or not math.isfinite(float(reset_timeout))
            or not 1 <= float(reset_timeout) <= 300):
        raise ValueError("invalid reset timeout")
    scenes = value.get("scenes", [])
    if not isinstance(scenes, list) or len(scenes) > 100:
        raise ValueError("invalid scenes")
    ids = set()
    for scene in scenes:
        if not isinstance(scene, dict) or not isinstance(scene.get("id"), str) or not scene["id"] or scene["id"] in ids:
            raise ValueError("invalid or duplicate scene ID")
        ids.add(scene["id"])
    mode = value.get("scene_switch_mode", "none")
    if mode not in ("none", "fixed", "restart", "hot"):
        raise ValueError("invalid scene_switch_mode")
    if mode in ("restart", "hot"):
        if value.get("kind") != "simulation" or not {"SelectScene", "Status"} <= set(interfaces):
            raise ValueError("scene switching requires a simulation adapter with SelectScene and Status")
    elif len(scenes) > 1:
        raise ValueError("multiple scenes require SelectScene support")
    selected_scene = value.get("selected_scene")
    if selected_scene is not None and selected_scene not in {item["id"] for item in scenes}:
        raise ValueError("selected_scene must belong to scenes")
    cameras = value.get("cameras", [])
    if not isinstance(cameras, list) or not all(isinstance(c, dict) and isinstance(c.get("id"), str) for c in cameras):
        raise ValueError("invalid camera declarations")
    camera_ids = [c["id"] for c in cameras]
    if (not camera_ids or len(camera_ids) != len(set(camera_ids))
            or not set(camera_ids) <= {"camera_front", "camera_left", "camera_right"}
            or "camera_front" not in camera_ids):
        raise ValueError("current observation contract requires camera_front and at most "
                         "camera_left/camera_right")
    for camera in cameras:
        for name in ("label", "role", "stream_path"):
            if name in camera and not isinstance(camera[name], str):
                raise ValueError(f"camera {name} must be a string")
        path = camera.get("stream_path", "")
        if path and (path.startswith("/") or any(part in {"", ".", ".."} for part in path.split("/"))
                     or any(char in path for char in "?#\\")):
            raise ValueError("invalid camera stream path")
        if "whep_url" in camera:
            validate_media_url(camera["whep_url"])
        if "mjpeg_url" in camera:
            validate_media_url(camera["mjpeg_url"])
    for field in ("media", "state", "action"):
        if field in value and not isinstance(value[field], dict):
            raise ValueError(f"{field} must be an object")
    media_base = value.get("media", {}).get("stream_base", "")
    validate_media_url(media_base)
    if value.get("media", {}).get("protocol", "whep") not in {"whep", "none"}:
        raise ValueError("unsupported media protocol")
    action = value.get("action", {})
    hand_contract = motion_contract in DEXTEROUS_HAND_CONTRACTS
    expected_dimensions = 20 if hand_contract else 14
    if action.get("dimensions", expected_dimensions) != expected_dimensions or action.get("angle_unit", "rad") != "rad":
        raise ValueError("action metadata contradicts the supported contract")
    expected_layout = CONTRACT_LAYOUTS[motion_contract]
    if action.get("layout", expected_layout) != expected_layout:
        raise ValueError("action layout contradicts the supported contract")
    if hand_contract:
        names = action.get("joint_names")
        if (not isinstance(names, list) or len(names) != 20
                or any(not isinstance(name, str) or not name for name in names)
                or len(set(names)) != 20):
            raise ValueError("dexterous hand requires 20 ordered, unique joint names")
        action_range = action.get("range")
        if (not isinstance(action_range, list) or len(action_range) != 2
                or any(isinstance(item, bool) or not isinstance(item, (int, float))
                       or not math.isfinite(float(item)) for item in action_range)
                or [float(item) for item in action_range] != [-1.0, 1.0]
                or "gripper_range" in action or "gripper_unit" in action):
            raise ValueError("dexterous hand action must use normalized [-1, 1] joint targets")
    else:
        _validate_gripper_contract(action.get("gripper_range", [0, 1]), "action")
    expected_space = {
        CONTRACT: "end_effector_pose",
        JOINT14_CONTRACT: "joint_position",
        SHADOW20_CONTRACT: "joint_position_normalized",
        WUJI20_CONTRACT: "joint_position_normalized",
        JOINT7_CONTRACT: "joint_position",
        EEF_POSE_CONTRACT: "end_effector_pose",
        SERIAL_POSE_CONTRACT: "end_effector_pose",
    }[motion_contract]
    if action.get("space", expected_space) != expected_space:
        raise ValueError("action space contradicts the supported contract")
    action_gripper_unit = None
    if not hand_contract:
        action_gripper_unit = action.get("gripper_unit", "normalized")
        if not isinstance(action_gripper_unit, str) or not action_gripper_unit:
            raise ValueError("action gripper unit must be a string")
    inputs = value.get("inputs", {})
    if not isinstance(inputs, dict) or not isinstance(inputs.get("available", False), bool):
        raise ValueError("invalid input capability")
    if inputs.get("available") and (isinstance(inputs.get("schema_version"), bool) or inputs.get("schema_version") != 2):
        raise ValueError("unsupported input schema")
    recording = value.get("recording", {})
    if not isinstance(recording, dict):
        raise ValueError("invalid recording contract")
    if caps.get("recording_export_available") and (
            isinstance(recording.get("schema_version"), bool) or recording.get("schema_version") != 1
            or recording.get("artifact_format") != "system0-recording-v1"):
        raise ValueError("unsupported recording export contract")
    state = value.get("state", {})
    if state.get("position_unit", "m") != "m" or state.get("pose_format", "xyz_xyzw") != "xyz_xyzw":
        raise ValueError("state metadata contradicts the supported contract")
    if motion_contract == JOINT14_CONTRACT and state.get(
            "joint_layout", expected_layout) != expected_layout:
        raise ValueError("state joint layout contradicts the supported contract")
    if motion_contract == SHADOW20_CONTRACT and (
            state.get("joint_layout") != "right_hand_joint24"
            or state.get("joint_count") != 24
            or state.get("hand_slot") != "right"):
        raise ValueError("Shadow Hand state must declare 24 joints in the right slot")
    if motion_contract == WUJI20_CONTRACT and (
            state.get("joint_layout") != "right_hand_joint20"
            or state.get("joint_count") != 20
            or state.get("hand_slot") != "right"):
        raise ValueError("Wuji Hand v1 state must declare 20 joints in the right slot")
    if not hand_contract:
        action_gripper_range = action.get("gripper_range", [0, 1])
        state_gripper_range = state.get("gripper_range", action_gripper_range)
        _validate_gripper_contract(state_gripper_range, "state")
        state_gripper_unit = state.get("gripper_unit", action_gripper_unit)
        if (not isinstance(state_gripper_unit, str) or not state_gripper_unit
                or state_gripper_unit != action_gripper_unit):
            raise ValueError("state and action gripper units must match")
        action_span = float(action_gripper_range[1]) - float(action_gripper_range[0])
        # Feedback can overshoot a command limit; conversely, a command guard
        # can include a small margin outside the declared feedback range (native
        # Desktop commands [-.1, 4], state [0, 4]). Preserve each declaration.
        if any(abs(float(s) - float(a)) > action_span * .05
               for s, a in zip(state_gripper_range, action_gripper_range)):
            raise ValueError("state gripper range allows only bounded feedback overshoot or command guard margin")
    if not isinstance(value.get("actuators", []), list) or not all(isinstance(x, str) for x in value.get("actuators", [])):
        raise ValueError("invalid actuators")
    from bindings.adapter_contract import validate_capability_manifest
    validate_capability_manifest(value)
    return copy.deepcopy(value)


def fetch_descriptor(connection, timeout=3):
    from rap_discovery import describe_input
    return describe_input(connection, timeout)


def discovery_error_detail(exc, limit=400):
    """Public, secret-free detail for one failed adapter Describe.

    Activation must show the concrete cause (ObservationError code, gRPC
    status, invalid contract field) instead of collapsing every failure into
    "adapter discovery failed".  URLs may carry inline credentials and remote
    errors may echo a bearer token; redact those before surfacing the text.
    """
    text = " ".join(str(exc or "").replace("\x00", " ").split())
    text = re.sub(r"(?i)(bearer\s+)[^\s]+", r"\1<redacted>", text)
    text = re.sub(
        r"(?i)((?:token|password|secret|authorization|api[_-]?key)\s*[=:]\s*)[^\s,;]+",
        r"\1<redacted>", text)
    text = re.sub(r"//[^/@\s]+@", "//<redacted>@", text)
    return text[:max(1, int(limit))]


def set_device_provider_registry(registry) -> None:
    """Bind the unified registry selected by the host (tests/future bridge)."""
    global _DEVICE_PROVIDER_REGISTRY
    _DEVICE_PROVIDER_REGISTRY = registry


class Registry:
    def __init__(self, path=None):
        self.connections = {}
        self.errors = {}
        self.provider_errors = {}
        self._provider_ids = set()
        self._removed_provider_ids = set()
        self.path = Path(path) if path else None
        if path:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("connections"), list):
                raise ValueError("invalid System0 connection registry")
            removed = data.get("removed_provider_ids", [])
            if (not isinstance(removed, list)
                    or any(not isinstance(key, str) or not key.strip()
                           for key in removed)):
                raise ValueError("invalid removed provider IDs")
            self._removed_provider_ids = {key.strip() for key in removed}
            for raw in data["connections"]:
                value = self.validate_connection(raw)
                key = value["id"]
                if key in self.connections:
                    raise ValueError("invalid or duplicate System0 connection ID")
                self.connections[key] = value
        self._load_device_providers()

    def _load_device_providers(self):
        """Atomically replace the in-memory provider view (never on disk).

        The persistent/in-memory rows are the baseline; rows previously owned
        by a provider are removed before selection so a refresh is idempotent
        and cannot lose a lease or an operator-owned connection.  Selection
        failure is fail-closed: the baseline rows stay, the old provider view
        is dropped, and the error is recorded as a sanitized diagnostic.
        """
        baseline = {
            key: value for key, value in self.connections.items()
            if key not in self._provider_ids
        }
        rows, errors = self._select_provider_rows(baseline)
        # One reference swap: readers never observe a half-removed view.
        self.connections = {**baseline, **rows}
        self._provider_ids = set(rows)
        self.provider_errors = errors

    def _select_provider_rows(self, baseline):
        errors = {}
        try:
            from plugins import device_providers as providers
        except Exception as exc:  # noqa: BLE001 - optional integration
            errors["#catalog"] = (
                f"device provider catalog unavailable: "
                f"{type(exc).__name__}: {exc}")
            return {}, errors
        try:
            specs, selection_errors = providers.selected_providers(
                "rap", registry=_DEVICE_PROVIDER_REGISTRY)
        except Exception as exc:  # noqa: BLE001 - never break startup import
            errors["#catalog"] = providers.sanitize_diagnostic(
                f"device provider selection failed: "
                f"{type(exc).__name__}: {exc}")
            return {}, errors
        for index, error in enumerate(
                providers.public_diagnostics(selection_errors)):
            errors[f"#catalog[{index}]"] = str(error)
        rows = {}
        for spec in specs:
            if spec.source == "builtin":
                continue
            try:
                raw = providers.rap_connection(spec)
                value = self.validate_connection(raw)
            except Exception as exc:  # noqa: BLE001 - one provider fails closed
                errors[spec.id] = providers.sanitize_diagnostic(
                    f"{type(exc).__name__}: {exc}")
                continue
            key = value["id"]
            # An operator removed this registration through the platform.
            # Keep the trusted deployment manifest intact, but do not revive
            # it on refresh/restart (including after an endpoint change).
            if key in self._removed_provider_ids:
                continue
            existing = baseline.get(key)
            if existing is not None:
                if existing == value:
                    continue
                errors[key] = (
                    "conflicts with existing System0 connection; "
                    "provider ignored")
                continue
            if key in rows:
                errors[key] = (
                    "duplicate provider connection; provider ignored")
                continue
            rows[key] = value
        return rows, errors

    def refresh_device_providers(self, registry=_UNSET):
        """Test/standalone helper: replace provider rows on this instance.

        The production host does **not** call this after boot: provider
        selection is startup-bound so VLA, System0Registry, ``SYSTEM0_BY_ID``
        and the InputPool cannot drift into a split state.  This helper keeps
        the registry object (persistent/in-memory rows, errors) and swaps only
        the derived provider rows; callers are responsible for re-running
        discovery/selection at the startup boundary.
        """
        if registry is not _UNSET:
            set_device_provider_registry(registry)
        self._load_device_providers()
        return self.provider_diagnostics()

    def is_provider_owned(self, key) -> bool:
        return str(key or "").strip() in self._provider_ids

    def provider_selection_marker(self, key):
        """The non-secret marker to persist for an explicitly activated row."""
        key = str(key or "").strip()
        if key not in self._provider_ids:
            return None
        connection = self.connections.get(key)
        if not connection:
            return None
        return {
            "source": PROVIDER_SELECTION_SOURCE,
            "id": key,
            "fingerprint": provider_connection_fingerprint(connection),
        }

    def provider_selection_error(self, record):
        """Why a persisted provider selection is no longer safe to execute.

        ``None`` means either "not provider-owned" (legacy user file, unchanged
        behaviour) or "provider and endpoint still match".  Any marker without
        a matching provider-owned connection is a fail-closed configuration
        error; the caller must keep the selected id visible but refuse motion.
        """
        if not isinstance(record, dict):
            return None
        marker = record.get("provider")
        if marker is None:
            return None
        if not isinstance(marker, dict):
            return "provider selection marker is invalid"
        if marker.get("source") != PROVIDER_SELECTION_SOURCE:
            return (
                "provider selection marker has an unknown source "
                f"{marker.get('source')!r}")
        key = str(marker.get("id") or "").strip()
        selected = str(record.get("system0") or "").strip()
        if not key or key != selected:
            return (
                "provider selection marker does not match the selected "
                f"System0 ({key or '<empty>'} != {selected or '<empty>'})")
        if key not in self._provider_ids:
            # Disabled/deleted provider, bad profile, or a same-id persistent
            # user row won the conflict: never let that become another robot.
            return (
                f"trusted RAP provider {key} is no longer the selected "
                "provider; the persisted selection was not reselected")
        connection = self.connections.get(key)
        if not connection:
            return f"trusted RAP provider {key} has no active endpoint"
        expected = provider_connection_fingerprint(connection)
        if marker.get("fingerprint") != expected:
            return (
                f"trusted RAP provider {key} endpoint/identity changed since "
                "it was activated")
        return None

    def provider_diagnostics(self) -> dict:
        """Sanitized provider diagnostics for inventory/central integration."""
        return dict(self.provider_errors)

    @staticmethod
    def validate_connection(raw):
        """Validate the small, user-editable part of a System0 connection.

        Adapter capabilities remain remote-owned.  The WebUI may only edit the
        endpoint identity and optional media URL, never capability flags.
        """
        if not isinstance(raw, dict):
            raise ValueError("invalid System0 connection")
        unknown = set(raw) - {"id", "label", "motion_addr", "media_stream_base", "tls", "token_env",
                             "role", "input_targets", "input_rate_hz"}
        if unknown:
            raise ValueError(f"unknown connection fields: {sorted(unknown)}")
        key = raw.get("id")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("invalid System0 connection ID")
        motion_addr = raw.get("motion_addr")
        if not isinstance(motion_addr, str) or not motion_addr.strip() or any(ch.isspace() for ch in motion_addr):
            raise ValueError("motion_addr must be a host:port address")
        media = raw.get("media_stream_base", "")
        try:
            media = validate_media_url(media)
        except ValueError as exc:
            raise ValueError("invalid media stream override") from exc
        # Motion clients are currently plaintext; do not advertise auth on
        # discovery while silently sending control traffic unauthenticated.
        if raw.get("tls") or raw.get("token_env"):
            raise ValueError("TLS/authenticated motion transport is not yet supported")
        result = {"id": key.strip(), "motion_addr": motion_addr.strip()}
        role = raw.get("role") or "executor"
        if role not in {"executor", "input"}:
            raise ValueError("role must be executor or input")
        if role == "input" or "input_targets" in raw or "input_rate_hz" in raw:
            targets = raw.get("input_targets", [])
            rate = raw.get("input_rate_hz", 5)
            validate_read_targets(targets)
            if (isinstance(rate, bool) or not isinstance(rate, (int, float))
                    or not math.isfinite(rate) or not 0 < rate <= 120):
                raise ValueError("input_rate_hz must be in (0, 120]")
            result.update(role=role, input_targets=targets, input_rate_hz=rate)
        for field in ("label", "media_stream_base"):
            if field in raw and raw[field] not in (None, ""):
                if not isinstance(raw[field], str):
                    raise ValueError(f"{field} must be a string")
                result[field] = raw[field].strip()
        return result

    def upsert(self, raw):
        """Persist one endpoint configuration without selecting it."""
        if self.path is None:
            raise ValueError("System0 registry is not configured for edits")
        raw_id = str(raw.get("id") or "").strip() if isinstance(raw, dict) else ""
        if raw_id in self._provider_ids:
            raise ValueError(
                f"System0 connection {raw_id} is provided by a trusted "
                "provider; edit its manifest instead")
        value = self.validate_connection(raw)
        connections = {**self.connections, value["id"]: value}
        self._write(connections)
        self.errors.pop(value["id"], None)
        return dict(value)

    def remove(self, key):
        if key not in self.connections:
            raise ValueError("unknown RAP connection")
        removed = self._removed_provider_ids | (
            {key} if key in self._provider_ids else set())
        self._write(
            {name: value for name, value in self.connections.items() if name != key},
            removed_provider_ids=removed)
        self._provider_ids.discard(key)
        self.errors.pop(key, None)

    def _write(self, connections, *, removed_provider_ids=None):
        if self.path is None:
            raise ValueError("System0 registry is not configured for edits")
        removed = (self._removed_provider_ids if removed_provider_ids is None
                   else removed_provider_ids)
        # Provider-owned rows are an in-memory contribution.  Never migrate
        # them into the operator's persistent file on an unrelated edit.
        payload = {"schema_version": 1, "connections": [
            value for key, value in connections.items()
            if key not in self._provider_ids]}
        if removed:
            payload["removed_provider_ids"] = sorted(removed)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        tmp.replace(self.path)
        self.connections = connections
        self._removed_provider_ids = set(removed)

    def resolve(self, key, legacy_profiles, fetch=fetch_descriptor):
        try:
            profile = self.probe(self.connections[key], fetch)
        except ValueError as exc:
            self.errors[key] = str(exc)
            raise
        self.errors.pop(key, None)
        return profile

    @staticmethod
    def probe(connection, fetch=fetch_descriptor):
        """Build a validated candidate without changing the live registry.

        Network discovery runs outside platform locks. The caller must check
        that the connection is still current before publishing this snapshot.
        """
        connection = copy.deepcopy(connection)
        key = connection["id"]
        try:
            value = fetch(connection)
        except Exception as exc:
            detail = discovery_error_detail(exc)
            message = f"{type(exc).__name__}: adapter discovery failed"
            if detail:
                message += f": {detail}"
            raise ValueError(message) from exc
        value = validate_descriptor(value, key)
        if connection.get("input_targets"):
            from system0_inputs import selected_targets
            selected_targets(connection, value)
        native = value.get("native_view") or {}
        declaration = {
            "runtime": value.get("runtime_id"),
            "boot": native.get("boot_id"),
            "devices": native.get("devices") or value.get("rap_devices"),
            "capabilities": native.get("capabilities") or value.get("rap_capabilities"),
            "media": value.get("media"),
            "action": value.get("action"),
            "execution": value.get("execution"),
            "scenes": value.get("scenes"),
        }
        revision = hashlib.sha256(json.dumps(
            declaration, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        profile = {
            "declaration_revision": revision,
            "id": key, "label": connection.get("label") or value.get("label") or key,
            "kind": value["kind"], "status": "deployed", "summary": value.get("summary", ""),
            "actuators": value.get("actuators", []), "checks": (),
            "scene_switch_mode": value.get("scene_switch_mode", "none"), "scenes": value.get("scenes", []),
            "scene_seed_available": bool(value.get("scene_seed_available")),
            "max_action_interpolation": int(value.get("execution", {}).get("max_action_interpolation", 0)),
            "action_chunk_alignment": value.get("execution", {}).get("action_chunk_alignment", False),
            "reset_timeout_s": float(value.get("execution", {}).get("reset_timeout_s", 10)),
            "descriptor_source": "adapter", "discovery_error": None,
            "descriptor": value,
            "connection": {
                "motion_addr": connection["motion_addr"],
                "media_stream_base": connection.get("media_stream_base", ""),
                "configured": True,
            },
        }
        profile.update({key: bool(value.get("capabilities", {}).get(key, False)) for key in FLAGS})
        from trajectory_replay import LAYOUTS, native_replay_contract
        replay_contract = native_replay_contract(value)
        if replay_contract is not None:
            profile["native_replay_contract"] = replay_contract
        methods = set(value["interfaces"])
        profile["platform_features"] = {
            # Task recording belongs to System 1.  Any adapter that exposes
            # read-only state plus observations can be sampled into the local
            # platform package; remote vendor bag export is an optional
            # diagnostic capability, not a prerequisite for recording.
            "recording": ("GetState" in methods and "GetObs" in methods),
            # The replay worker uses platform-owned measured points plus
            # ExecuteActionChunk; the old motion ``Teleoperation`` RPC is not
            # part of the RAP contract. Require the real teleop capability and
            # a supported action layout instead.
            "takeover_replay": replay_contract is not None or (
                {"GetState", "ExecuteActionChunk", "SafeStop"} <= methods
                and bool(profile.get("teleop_available"))
                and value.get("action", {}).get("layout") in LAYOUTS),
        }
        # These profile fields describe platform UI features. The descriptor and
        # machine capability manifest continue to describe only remote RPCs.
        profile["recording_available"] = profile["platform_features"]["recording"]
        profile["takeover_replay_available"] = profile["platform_features"]["takeover_replay"]
        return profile
