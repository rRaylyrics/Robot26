"""VLA profile: a declarative "what data does this VLA service need" spec.

A profile describes everything the platform must know to talk to someone's own
VLA inference server WITHOUT writing platform-side code:

- which robot-state vectors the model consumes (arm keys + pose format),
- which camera views it expects and under which keys,
- whether it wants the task's first frame,
- how instruction / task / prompt_variant keys are named,
- how the response action chunk is laid out.

Registry entries (platform vla_backends.json) reference a profile either
directly::

    {"id": "my-vla", "uri": "ws://...", "profile": {...}}

or through a named preset with optional overrides::

    {"id": "my-wallx", "uri": "ws://...", "preset": "wallx-dual-arm",
     "profile": {"views": [{"key": "cam_high", "source": "camera_front"}]}}

``resolve_profile`` merges preset + overrides + defaults into one concrete
spec; an absent profile resolves to the Wall-X dual-arm layout, which is
byte-for-byte what the legacy hardcoded encoder produced.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from typing import Any


class VLAProfileError(ValueError):
    """The VLA profile spec is invalid."""


# ---------------------------------------------------------------------------
# Built-in presets
# ---------------------------------------------------------------------------

#: The exact observation contract the platform always used for Wall-X /
#: harrix-msgpack services (follow1_pos/follow2_pos 7D states, three camera
#: views, pred.follow{1,2}_pos [T,7] responses).
WALLX_DUAL_ARM_PROFILE: dict[str, Any] = {
    # "native" preserves the selected runtime's historical policy contract.
    # init_ee_pose explicitly binds both observations and action command frame.
    "pose_reference": "native",
    "gripper_convention": None,
    "gripper_calibration": None,
    "state": {
        "format": "dual_arm_dict",
        "left_key": "follow1_pos",
        "right_key": "follow2_pos",
        "pose": "euler_xyz",
    },
    "views": [
        {"key": "camera_front", "source": "camera_front"},
        {"key": "camera_left", "source": "camera_left"},
        {"key": "camera_right", "source": "camera_right"},
    ],
    "task_first_frame": {
        "enabled": False,
        "key": "task_first_frame",
        "source": "camera_front",
    },
    "instruction": {
        "key": "instruction",
        "task_key": "task",
        "prompt_variant": True,
    },
    "response": {
        "container": "pred",
        "left_key": "follow1_pos",
        "right_key": "follow2_pos",
        "layout": "dual_7",
    },
}

#: Presets the registry/UI may name. ``wallx-dual-arm`` is the implicit
#: default for every backend that declares no profile at all.
BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    "wallx-dual-arm": WALLX_DUAL_ARM_PROFILE,
}

_STATE_FORMATS = ("dual_arm_dict",)
_STATE_POSES = ("euler_xyz", "quat_xyzw")
_RESPONSE_LAYOUTS = ("dual_7",)
_VIEW_KEY_MAX = 64
_MAX_VIEWS = 8

#: Reserved view-source name the platform fills with the run's first frame
#: when task_first_frame.enabled (NOT a camera — injected by the runner).
FIRST_FRAME_SOURCE = "task_first_frame"


def _is_mapping(value: Any) -> bool:
    return isinstance(value, Mapping)


def _identifier(value: Any, what: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise VLAProfileError(f"{what} must be a string")
    text = value.strip()
    if not text:
        if allow_empty:
            return ""
        raise VLAProfileError(f"{what} must not be empty")
    if len(text) > _VIEW_KEY_MAX:
        raise VLAProfileError(f"{what} is longer than {_VIEW_KEY_MAX} characters")
    return text


def _validate_state(raw: Any) -> dict[str, Any]:
    spec = copy.deepcopy(WALLX_DUAL_ARM_PROFILE["state"])
    if raw is None:
        return spec
    if not _is_mapping(raw):
        raise VLAProfileError("profile.state must be a mapping")
    if "format" in raw:
        fmt = str(raw["format"]).strip()
        if fmt not in _STATE_FORMATS:
            raise VLAProfileError(
                f"profile.state.format must be one of {_STATE_FORMATS}"
            )
        spec["format"] = fmt
    for key in ("left_key", "right_key"):
        if key in raw:
            spec[key] = _identifier(raw[key], f"profile.state.{key}")
    if "pose" in raw:
        pose = str(raw["pose"]).strip()
        if pose not in _STATE_POSES:
            raise VLAProfileError(
                f"profile.state.pose must be one of {_STATE_POSES}"
            )
        spec["pose"] = pose
    return spec


def _validate_views(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return copy.deepcopy(WALLX_DUAL_ARM_PROFILE["views"])
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise VLAProfileError("profile.views must be a list")
    if len(raw) > _MAX_VIEWS:
        raise VLAProfileError(f"profile.views may list at most {_MAX_VIEWS} cameras")
    seen: set[str] = set()
    views: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        if not _is_mapping(item):
            raise VLAProfileError(f"profile.views[{index}] must be a mapping")
        key = _identifier(item.get("key"), f"profile.views[{index}].key")
        source = _identifier(item.get("source"), f"profile.views[{index}].source")
        if key in seen:
            raise VLAProfileError(f"profile.views has a duplicate key: {key}")
        seen.add(key)
        views.append({"key": key, "source": source})
    return views


def _validate_first_frame(raw: Any) -> dict[str, Any]:
    spec = copy.deepcopy(WALLX_DUAL_ARM_PROFILE["task_first_frame"])
    if raw is None:
        return spec
    if isinstance(raw, bool):
        spec["enabled"] = raw
        return spec
    if not _is_mapping(raw):
        raise VLAProfileError("profile.task_first_frame must be a mapping or a bool")
    if "enabled" in raw:
        spec["enabled"] = bool(raw["enabled"])
    if "key" in raw:
        spec["key"] = _identifier(raw["key"], "profile.task_first_frame.key")
    if "source" in raw:
        spec["source"] = _identifier(
            raw["source"], "profile.task_first_frame.source"
        )
    return spec


def _validate_instruction(raw: Any) -> dict[str, Any]:
    spec = copy.deepcopy(WALLX_DUAL_ARM_PROFILE["instruction"])
    if raw is None:
        return spec
    if not _is_mapping(raw):
        raise VLAProfileError("profile.instruction must be a mapping")
    if "key" in raw:
        spec["key"] = _identifier(raw["key"], "profile.instruction.key")
    if "task_key" in raw:
        spec["task_key"] = _identifier(raw["task_key"], "profile.instruction.task_key")
    if "prompt_variant" in raw:
        spec["prompt_variant"] = bool(raw["prompt_variant"])
    return spec


def _validate_response(raw: Any) -> dict[str, Any]:
    spec = copy.deepcopy(WALLX_DUAL_ARM_PROFILE["response"])
    if raw is None:
        return spec
    if not _is_mapping(raw):
        raise VLAProfileError("profile.response must be a mapping")
    if "container" in raw:
        # "pred" (default) = read response.pred, falling back to top level —
        # the legacy behavior. "" = always read the top level. Any other key
        # is read strictly (absent = protocol error).
        spec["container"] = _identifier(
            raw["container"], "profile.response.container", allow_empty=True
        )
    for key in ("left_key", "right_key"):
        if key in raw:
            spec[key] = _identifier(raw[key], f"profile.response.{key}")
    if "layout" in raw:
        layout = str(raw["layout"]).strip()
        if layout not in _RESPONSE_LAYOUTS:
            raise VLAProfileError(
                f"profile.response.layout must be one of {_RESPONSE_LAYOUTS}"
            )
        spec["layout"] = layout
    return spec


def resolve_profile(spec: Mapping[str, Any] | None) -> dict[str, Any]:
    """Merge a registry/UI ``{preset, profile}`` document into a concrete spec.

    ``spec`` may be None (= Wall-X default), a bare profile mapping, or a
    wrapper ``{"preset": name, "profile": {...overrides}}``. Every section is
    optional; absent sections fall back to the preset (or the Wall-X default).
    Unknown keys raise — a typo must fail loudly, not silently no-op.
    """
    if spec is None:
        return resolve_profile({})
    if not _is_mapping(spec):
        raise VLAProfileError("vla profile must be a mapping")

    raw = dict(spec)
    preset_name = str(raw.pop("preset", "") or "").strip()
    overrides = raw.pop("profile", None)
    digest = raw.pop("action_contract_digest", None)
    if digest is not None and (not isinstance(digest, str) or
            not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
        raise VLAProfileError("invalid action_contract_digest")
    unknown_wrapper = set(raw) - {
        "state", "views", "task_first_frame", "instruction", "response", "pose_reference", "gripper_convention", "gripper_calibration"
    }
    if unknown_wrapper:
        raise VLAProfileError(
            "vla profile has unknown fields: "
            + ", ".join(sorted(unknown_wrapper))
        )

    base: dict[str, Any] = copy.deepcopy(
        BUILTIN_PRESETS.get(preset_name or "wallx-dual-arm", WALLX_DUAL_ARM_PROFILE)
    )
    if preset_name and preset_name not in BUILTIN_PRESETS:
        raise VLAProfileError(
            f"unknown vla profile preset: {preset_name!r} "
            f"(known: {', '.join(sorted(BUILTIN_PRESETS))})"
        )
    # A bare profile document carries its sections at the top level (alongside
    # the reserved "preset"/"profile" keys).
    bare = {
        key: raw[key]
        for key in ("state", "views", "task_first_frame", "instruction", "response", "pose_reference", "gripper_convention", "gripper_calibration")
        if key in raw
    }
    merged: dict[str, Any] = dict(base)
    for source in (bare, overrides):
        if source is None:
            continue
        if not _is_mapping(source):
            raise VLAProfileError("vla profile overrides must be a mapping")
        for key, value in source.items():
            if key not in merged:
                raise VLAProfileError(f"vla profile has an unknown section: {key}")
            # Sections merge shallowly: mappings are patched key-by-key,
            # lists (views) replace wholesale — a view checklist IS the list.
            if _is_mapping(value) and _is_mapping(merged[key]):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value

    resolved = {
        "pose_reference": merged['pose_reference'],
        "gripper_convention": merged['gripper_convention'],
        "gripper_calibration": merged['gripper_calibration'],
        "state": _validate_state(merged["state"]),
        "views": _validate_views(merged["views"]),
        "task_first_frame": _validate_first_frame(merged["task_first_frame"]),
        "instruction": _validate_instruction(merged["instruction"]),
        "response": _validate_response(merged["response"]),
    }
    if resolved['pose_reference'] not in ('native', 'init_ee_pose'):
        raise VLAProfileError('profile.pose_reference must be native or init_ee_pose')
    if resolved['gripper_convention'] not in (None, 'native', 'normalized_01'):
        raise VLAProfileError('profile.gripper_convention must be native or normalized_01')
    if resolved['gripper_calibration'] is not None:
        from .model_gripper import validate_calibration
        resolved['gripper_calibration'] = validate_calibration(resolved['gripper_calibration'])
        if resolved['gripper_convention'] != 'native':
            raise VLAProfileError('gripper_calibration requires gripper_convention=native')
    if resolved['pose_reference'] == 'init_ee_pose' and resolved['gripper_convention'] is None:
        raise VLAProfileError('init_ee_pose requires an explicit gripper_convention')
    if (resolved['pose_reference'] == 'init_ee_pose' and resolved['gripper_convention'] == 'native'
            and resolved['gripper_calibration'] is None):
        raise VLAProfileError('native model gripper requires explicit gripper_calibration')
    if resolved['pose_reference'] == 'native' and resolved['gripper_convention'] is not None:
        raise VLAProfileError('explicit gripper_convention currently requires init_ee_pose')
    if resolved["state"]["left_key"] == resolved["state"]["right_key"]:
        raise VLAProfileError(
            "profile.state.left_key and right_key must be different"
        )
    if resolved["response"]["left_key"] == resolved["response"]["right_key"]:
        raise VLAProfileError(
            "profile.response.left_key and right_key must be different"
        )
    first = resolved["task_first_frame"]
    if first["enabled"] and not first["key"]:
        raise VLAProfileError("profile.task_first_frame.key must not be empty")
    if first["enabled"] and first["key"] in {
        entry["key"] for entry in resolved["views"]
    }:
        raise VLAProfileError(
            "profile.task_first_frame.key collides with a view key: "
            + first["key"]
        )
    if not resolved["views"] and not first["enabled"]:
        # A state-only VLA is legal but almost certainly a checklist mistake
        # on a vision platform — say so explicitly in the error message.
        raise VLAProfileError(
            "profile.views is empty: declare at least one camera view, or "
            "enable task_first_frame"
        )
    return resolved


def required_view_sources(profile: Mapping[str, Any]) -> list[str]:
    """Platform-side view names the runner must capture/provide per cycle."""
    resolved = profile
    sources = [entry["source"] for entry in resolved.get("views", [])]
    first = resolved.get("task_first_frame") or {}
    if first.get("enabled"):
        sources.append(FIRST_FRAME_SOURCE)
    return sources


def describe_profile(profile: Mapping[str, Any]) -> dict[str, Any]:
    """Compact human-facing summary (used by the platform/API for display)."""
    resolved = profile
    first = resolved.get("task_first_frame") or {}
    return {
        "pose_reference": resolved['pose_reference'],
        "gripper_convention": resolved['gripper_convention'],
        "state": {
            "keys": [
                resolved["state"]["left_key"],
                resolved["state"]["right_key"],
            ],
            "pose": resolved["state"]["pose"],
            "arm_dims": 7 if resolved["state"]["pose"] == "euler_xyz" else 8,
        },
        "views": [dict(entry) for entry in resolved.get("views", [])],
        "task_first_frame": {
            "enabled": bool(first.get("enabled")),
            "key": first.get("key"),
            "source": first.get("source"),
        },
        "instruction": dict(resolved.get("instruction") or {}),
        "response": dict(resolved.get("response") or {}),
    }


__all__ = [
    "BUILTIN_PRESETS",
    "FIRST_FRAME_SOURCE",
    "VLAProfileError",
    "WALLX_DUAL_ARM_PROFILE",
    "describe_profile",
    "required_view_sources",
    "resolve_profile",
]


def declared_action_profile(metadata):
    """Decode the model owner's versioned Cartesian action declaration."""
    contract = metadata.get("action_contract") if isinstance(metadata, dict) else None
    if contract is None:
        return None
    if not isinstance(contract, dict):
        raise VLAProfileError("action_contract must be an object")
    schema = contract.get("schema")
    if schema not in ("wallx.action-contract/v1", "wallx.action-contract/v2"):
        raise VLAProfileError("unsupported model action contract schema")
    observation_relative = schema == "wallx.action-contract/v2"
    expected = {
        "layout": "dual_arm_xyz_rpy_gripper",
        "position_unit": "m",
        "angle_unit": "rad",
        "pose_reference": "observation" if observation_relative else "init_ee_pose",
    }
    for key, value in expected.items():
        if contract.get(key) != value:
            raise VLAProfileError(f"unsupported model action contract {key}")
    extension = contract.get("observation_contract")
    if extension is not None:
        if (observation_relative or not isinstance(extension, dict)
                or extension.get("schema") != "xr.vla.observation-references/v1"):
            raise VLAProfileError("unsupported model observation_contract")
    profile = {
        "pose_reference": "init_ee_pose",
        "gripper_convention": contract.get("gripper_convention"),
    }
    if "gripper_calibration" in contract:
        profile["gripper_calibration"] = contract["gripper_calibration"]
    validated = resolve_profile({"profile": profile})
    profile = {key: validated[key] for key in profile}
    if observation_relative or extension is not None:
        reference_contract = contract if extension is None else extension
        references = reference_contract.get("observation_references")
        if (not isinstance(references, list) or not references
                or any(ref not in ("native", "init_ee_pose") for ref in references)
                or len(references) != len(set(references))):
            raise VLAProfileError("invalid model observation_references")
        if extension is not None and references[0] != "init_ee_pose":
            raise VLAProfileError("observation extension must preserve the legacy preferred frame")
        if "native" in references:
            unit = reference_contract.get("native_gripper_unit")
            if (unit != "rad" or profile["gripper_convention"] != "native"
                    or profile.get("gripper_calibration") is None):
                raise VLAProfileError("native observation requires calibrated rad gripper opening")
            profile["native_gripper_unit"] = unit
        profile["observation_references"] = list(references)
    return profile


def observation_references(option):
    return (option.get("declared_action_profile") or {}).get("observation_references", ())


def action_contract_digest(declaration):
    from hashlib import sha256
    import json
    encoded = json.dumps(declaration, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "sha256:" + sha256(encoded.encode()).hexdigest()
