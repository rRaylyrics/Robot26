"""Compare approved, non-secret expectations with a saved RAP Describe.

Offline only: no RAP Read/Write, native driver creation or device discovery.
This validates exact declared facts, not calibration or physical acceptance.
"""
import argparse
import json
from pathlib import Path

from google.protobuf.json_format import ParseDict
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb

CONFIG_KEYS = {"runtime_id", "protocol_version", "expect_all_read_only", "expect_healthy",
               "require_status", "expect_capabilities"}
SEMANTIC_FIELDS = {"reference_frame", "position_unit", "angle_unit", "pose_format", "encoding",
                   "scalar_closed", "scalar_open", "gripper_unit", "gripper_normalization",
                   "normalization", "scalar_limits", "tool_reference", "unit", "machine_id"}


def compare(actual, expected, location, errors):
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            errors.append(f"{location}: expected object, got {actual!r}")
            return
        for key, value in expected.items():
            if key not in actual:
                errors.append(f"{location}.{key}: missing in Describe")
            else:
                compare(actual[key], value, f"{location}.{key}", errors)
    elif actual != expected:
        errors.append(f"{location}: expected {expected!r}, got {actual!r}")


def inspect(description, config):
    errors = []
    if not description.runtime_id:
        errors.append("runtime_id must be nonempty")
    if config["runtime_id"] != description.runtime_id:
        errors.append(f"runtime_id: expected {config['runtime_id']!r}, got {description.runtime_id!r}")
    if str(description.protocol_version) != config["protocol_version"]:
        errors.append(f"protocol_version: expected {config['protocol_version']!r}, got {description.protocol_version!r}")
    if config["expect_all_read_only"]:
        for cap in description.capabilities:
            if cap.definition.access != "read":
                errors.append(f"non-read capability registered: {cap.instance_id}.{cap.capability}")
        if description.execution.control:
            errors.append("execution.control must be disabled for a read-only deployment")
    if config["require_status"] and not description.HasField("status"):
        errors.append("status.healthy required but status is absent")
    if config["expect_healthy"] and (not description.HasField("status") or not description.status.healthy):
        errors.append("service is not currently healthy")

    devices = {}
    for device in description.devices:
        if not device.instance_id or device.instance_id in devices:
            errors.append(f"empty or duplicate device instance_id: {device.instance_id!r}")
        devices[device.instance_id] = device
    capabilities = {}
    for cap in description.capabilities:
        key = cap.instance_id + "." + cap.capability
        if key in capabilities or not cap.instance_id or not cap.capability:
            errors.append(f"empty or duplicate capability key: {key}")
            continue
        capabilities[key] = cap
    declared_devices = {cap.instance_id for cap in description.capabilities}
    for instance_id in declared_devices - devices.keys():
        errors.append(f"capability refers to missing device: {instance_id}")

    for key, expectation in config["expect_capabilities"].items():
        if key not in capabilities:
            errors.append(f"expect_capabilities.{key}: capability is not registered")
            continue
        cap = capabilities[key]
        device = devices.get(cap.instance_id)
        device_semantics = dictionary(device.semantics) if device else {}
        definition_semantics = dictionary(cap.definition.semantics)
        for field, expected in expectation.items():
            if field == "contract":
                compare(dictionary(cap.contract), expected, key + ".contract", errors)
            elif field == "binding_digest":
                compare(cap.binding_digest, expected, key + ".binding_digest", errors)
            elif field == "joint_count":
                if "joint_count" not in device_semantics:
                    errors.append(f"{key}.device_semantics.joint_count: missing (not inferred from array length)")
                else:
                    compare(device_semantics["joint_count"], expected, key + ".device_semantics.joint_count", errors)
            else:
                # Only existing declaration locations are compared.  An absent
                # optional semantics field is open evidence, never a fabricated failure
                # in a source that never claimed it.  No location -> red.
                found = []
                for label, values in (("device_semantics", device_semantics),
                                      ("definition_semantics", definition_semantics)):
                    if field in values:
                        found.append(f"{key}.{label}.{field}")
                        compare(values[field], expected, f"{key}.{label}.{field}", errors)
                if not found:
                    errors.append(f"{key}.semantics.{field}: missing in both device and definition")
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="Approved non-secret expectations, not SDK credentials")
    parser.add_argument("--describe", required=True, type=Path, help="Complete protobuf JSON; not a devices-only view")
    parser.add_argument("--output", type=Path, help="NEW result path; never overwrites prior evidence")
    args = parser.parse_args(argv)
    if args.output and args.output.exists():
        parser.error(f"refusing to replace existing result: {args.output}")
    errors = []
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("config must be a JSON object")
        unknown = sorted(set(config) - CONFIG_KEYS)
        if unknown:
            raise ValueError(f"unknown config keys: {unknown}")
        if not isinstance(config["runtime_id"], str) or not config["runtime_id"]:
            raise ValueError("config.runtime_id must be a nonempty string")
        if config["protocol_version"] != "3":
            raise ValueError("this preflight supports RAP protocol_version='3' only")
        for field, default in (("expect_all_read_only", True), ("expect_healthy", True), ("require_status", False)):
            config.setdefault(field, default)
            if not isinstance(config[field], bool):
                raise ValueError(f"{field} must be boolean")
        if not config["expect_all_read_only"]:
            raise ValueError("this tool is read-only only; expect_all_read_only must be true")
        if config["require_status"] and not config["expect_healthy"]:
            raise ValueError("require_status requires expect_healthy=true for a healthy read-only gate")
        if "expect_capabilities" not in config or not config["expect_capabilities"]:
            raise ValueError("expect_capabilities is required and must name at least one actual capability; empty-capability-pass is not onboarding acceptance")
        expectations = config["expect_capabilities"]
        if not isinstance(expectations, dict) or any(
                not isinstance(k, str) or "." not in k or not isinstance(v, dict)
                or not (set(v) <= {"joint_count", "contract", "binding_digest", *SEMANTIC_FIELDS})
                for k, v in expectations.items()):
            raise ValueError("expect_capabilities requires device.capability -> supported, non-secret expected fields")
        description = ParseDict(json.loads(args.describe.read_text(encoding="utf-8")), pb.Description())
        errors = inspect(description, config)
    except (ValueError, TypeError, KeyError, OSError, json.JSONDecodeError) as exc:
        errors.append(f"invalid input: {exc}")
    report = {"verdict": "PASS" if not errors else "FAIL", "errors": errors,
              "scope": "Saved declarations only; no RPC, measured device I/O, calibration, media or physical acceptance."}
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        try:
            with args.output.open("x", encoding="utf-8") as file:
                file.write(text)
        except OSError as exc:
            errors.append(f"cannot create new report: {exc}")
            report = {"verdict": "FAIL", "errors": errors, "scope": report["scope"]}
            text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    print(text, end="")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
